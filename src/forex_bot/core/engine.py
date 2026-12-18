from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from forex_bot.analysis.signal_engine import SignalEngine
from forex_bot.core.audit import DecisionAuditLogger, NotificationDispatcher, NotificationEvent
from forex_bot.core.state_machine import BotStateMachine
from forex_bot.execution.base_broker import BrokerAdapter, BrokerError, OrderRequest
from forex_bot.execution.retry import RetryExecutor
from forex_bot.risk.drawdown_guard import DrawdownGuard
from forex_bot.risk.position_sizer import PositionSizer
from forex_bot.risk.pre_trade_gates import PreTradeGatekeeper
from forex_bot.risk.trade_manager import TradeManager
from forex_bot.shared.models import (
    BotConfig,
    BotState,
    Candle,
    DecisionAuditRecord,
    DecisionType,
    EconomicEvent,
    PriceTick,
    SentimentSnapshot,
    TradePosition,
)
from forex_bot.wallet.ledger import InsufficientFundsError, WalletLedgerService


class TradingEngine:
    """Orchestrates one bot instance: FSM, guardrails, analysis, execution, and ledger settlement."""

    def __init__(
        self,
        config: BotConfig,
        broker: BrokerAdapter,
        wallet_service: WalletLedgerService,
        signal_engine: SignalEngine | None = None,
        gatekeeper: PreTradeGatekeeper | None = None,
        position_sizer: PositionSizer | None = None,
        trade_manager: TradeManager | None = None,
        audit_logger: DecisionAuditLogger | None = None,
        notifier: NotificationDispatcher | None = None,
        retry_executor: RetryExecutor | None = None,
    ) -> None:
        self.config = config
        self.broker = broker
        self.wallet_service = wallet_service
        self.fsm = BotStateMachine(BotState.IDLE)
        self.signal_engine = signal_engine or SignalEngine()
        self.gatekeeper = gatekeeper or PreTradeGatekeeper()
        self.position_sizer = position_sizer or PositionSizer()
        self.trade_manager = trade_manager or TradeManager()
        self.drawdown_guard = DrawdownGuard(config.allocated_capital, config.max_daily_drawdown_pct)
        self.audit_logger = audit_logger or DecisionAuditLogger()
        self.notifier = notifier or NotificationDispatcher()
        self.retry_executor = retry_executor or RetryExecutor(sleep_fn=lambda _: None)

    @property
    def state(self) -> BotState:
        return self.fsm.state

    def start(self) -> None:
        self.fsm.transition(BotState.ACTIVE, "User started bot.")
        self._notify("INFO", "Bot Started", f"Bot {self.config.bot_id} is now ACTIVE.")

    def graceful_pause(self) -> None:
        """Stops opening new trades while letting existing open positions hit SL/TP."""
        self.fsm.transition(BotState.PAUSED_GRACEFUL, "User requested graceful pause.")
        self._notify("INFO", "Bot Paused", "Graceful pause enabled: monitoring open positions only.")

    def resume(self) -> None:
        self.fsm.transition(BotState.ACTIVE, "User resumed bot.")
        self._notify("INFO", "Bot Resumed", f"Bot {self.config.bot_id} resumed ACTIVE trading.")

    def emergency_stop(self, ticks: dict[str, PriceTick]) -> list[TradePosition]:
        """Panic Button: immediately closes all open positions at market price and releases margin."""
        if self.fsm.state != BotState.IDLE:
            self.fsm.transition(BotState.EMERGENCY_CLOSING, "Emergency close triggered by user.")
        closed: list[TradePosition] = []
        open_positions = self.retry_executor.run(
            "list_open_positions", lambda: self.broker.list_open_positions(self.config.magic_number)
        )
        for pos in open_positions:
            tick = ticks.get(pos.symbol)
            if tick is None:
                continue
            closed_pos = self._close_and_settle(pos, tick, reason="EMERGENCY_CLOSE")
            closed.append(closed_pos)

        self.fsm.transition(BotState.IDLE, "Emergency close complete; all positions flat.")
        self._notify("CRITICAL", "Emergency Stop Executed", f"Closed {len(closed)} open position(s).")
        return closed

    def step(
        self,
        now_utc: datetime,
        ticks: dict[str, PriceTick],
        candles_by_pair: dict[str, list[Candle]],
        events: list[EconomicEvent] | None = None,
        sentiments: dict[str, SentimentSnapshot] | None = None,
    ) -> list[DecisionAuditRecord]:
        """Runs one full evaluation cycle across monitoring, risk checks, and entry execution."""
        events = events or []
        sentiments = sentiments or {}
        cycle_decisions: list[DecisionAuditRecord] = []

        if self.fsm.state in {BotState.IDLE, BotState.STOPPED_RISK_LIMIT}:
            return cycle_decisions

        # 1. Broker connectivity check & automatic recovery
        if not self.broker.health_check():
            if self.fsm.state != BotState.ERROR_DISCONNECTED:
                self.fsm.transition(BotState.ERROR_DISCONNECTED, "Broker health check failed.")
                self._notify("CRITICAL", "Broker Disconnected", "Trading paused until broker connection recovers.")
            return cycle_decisions
        if self.fsm.state == BotState.ERROR_DISCONNECTED:
            self.fsm.transition(BotState.ACTIVE, "Broker connection restored.")
            self._notify("INFO", "Broker Reconnected", "Connection restored; resuming ACTIVE state.")

        wallet = self.wallet_service.get_wallet(self.config.wallet_id)
        self.drawdown_guard.maybe_reset_day(now_utc, wallet.allocated_capital)

        # 2. Monitor & manage all open trades (SL/TP, break-even, trailing stop)
        open_positions = self.retry_executor.run(
            "list_open_positions", lambda: self.broker.list_open_positions(self.config.magic_number)
        )
        closed_symbols_this_cycle: set[str] = set()
        if self.fsm.monitors_open_positions:
            open_positions, closed_symbols_this_cycle = self._manage_open_positions(open_positions, ticks)

        # 3. Evaluate daily drawdown circuit breaker
        floating_pnl = Decimal("0")
        for pos in open_positions:
            if pos.symbol in ticks:
                floating_pnl += self.broker.compute_floating_pnl(pos, ticks[pos.symbol])

        breached, total_daily_pnl = self.drawdown_guard.is_breached(floating_pnl)
        if breached:
            if self.config.close_positions_on_drawdown:
                for pos in list(open_positions):
                    if pos.symbol in ticks:
                        self._close_and_settle(pos, ticks[pos.symbol], reason="RISK_LIMIT")
            self.fsm.transition(
                BotState.STOPPED_RISK_LIMIT,
                f"Daily drawdown limit hit (daily PnL={total_daily_pnl}).",
            )
            self._notify(
                "CRITICAL",
                "Daily Drawdown Kill-Switch Triggered",
                f"Bot halted at daily PnL {total_daily_pnl} (limit -{self.config.max_daily_drawdown_pct * 100:.1f}%).",
            )
            record = DecisionAuditRecord(
                bot_id=self.config.bot_id,
                symbol="ALL",
                bot_state=self.fsm.state,
                decision=DecisionType.BLOCKED_DRAWDOWN,
                reason=f"Daily drawdown breached: {total_daily_pnl}",
                indicators_snapshot={"daily_pnl": str(total_daily_pnl)},
                timestamp=now_utc,
            )
            self.audit_logger.log(record)
            cycle_decisions.append(record)
            return cycle_decisions

        # 4. Graceful pause allows monitoring only — skip new entries
        if self.fsm.state == BotState.PAUSED_GRACEFUL:
            return cycle_decisions

        # 5. Session filter state management
        if not self.gatekeeper.is_within_session(now_utc, self.config):
            self.fsm.transition(BotState.PAUSED_SESSION, "Outside configured trading session.")
            for symbol in self.config.target_pairs:
                rec = DecisionAuditRecord(
                    bot_id=self.config.bot_id,
                    symbol=symbol,
                    bot_state=self.fsm.state,
                    decision=DecisionType.BLOCKED_SESSION,
                    reason="Outside trading session window.",
                    indicators_snapshot={"hour_utc": now_utc.hour},
                    timestamp=now_utc,
                )
                self.audit_logger.log(rec)
                cycle_decisions.append(rec)
            return cycle_decisions
        if self.fsm.state == BotState.PAUSED_SESSION:
            self.fsm.transition(BotState.ACTIVE, "Entered active trading session.")

        # 6. Pair-level news blackout, signal evaluation, and order dispatch
        any_news_blackout = False
        open_by_pair: dict[str, int] = {}
        for pos in open_positions:
            open_by_pair[pos.symbol] = open_by_pair.get(pos.symbol, 0) + 1

        for symbol in self.config.target_pairs:
            if symbol in closed_symbols_this_cycle:
                continue  # Prevent immediate same-tick re-entry right after TP/SL close
            tick = ticks.get(symbol)
            if tick is None:
                continue

            news_event = self.gatekeeper.find_active_news_blackout(
                symbol, now_utc, events, self.config.news_blackout_minutes
            )
            if news_event is not None:
                any_news_blackout = True
                if self.fsm.state == BotState.ACTIVE:
                    self.fsm.transition(BotState.PAUSED_NEWS, f"High-impact event: {news_event.title}")
                    self._notify("WARNING", "News Blackout Active", f"Paused entries for {news_event.title}.")
                rec = DecisionAuditRecord(
                    bot_id=self.config.bot_id,
                    symbol=symbol,
                    bot_state=self.fsm.state,
                    decision=DecisionType.BLOCKED_NEWS,
                    reason=f"Blocked by high-impact news: {news_event.currency} {news_event.title}",
                    indicators_snapshot={"event": news_event.title, "spread_pips": tick.spread_pips},
                    timestamp=now_utc,
                )
                self.audit_logger.log(rec)
                cycle_decisions.append(rec)
                continue

            if self.fsm.state == BotState.PAUSED_NEWS and not any_news_blackout:
                self.fsm.transition(BotState.ACTIVE, "News blackout window cleared.")

            # Evaluate confluence signal
            signal = self.signal_engine.evaluate(
                symbol=symbol,
                config=self.config,
                candles_by_pair=candles_by_pair,
                sentiment=sentiments.get(symbol),
                spread_pips=tick.spread_pips,
            )

            if signal.side is None:
                rec = DecisionAuditRecord(
                    bot_id=self.config.bot_id,
                    symbol=symbol,
                    bot_state=self.fsm.state,
                    decision=signal.decision,
                    reason=signal.reason,
                    indicators_snapshot=signal.indicators_snapshot,
                    timestamp=now_utc,
                )
                self.audit_logger.log(rec)
                cycle_decisions.append(rec)
                continue

            # Build position plan & check final pre-trade gates (spread, margin, max open)
            wallet = self.wallet_service.get_wallet(self.config.wallet_id)
            plan = self.position_sizer.build_plan(symbol, signal.side, tick, self.config, wallet.allocated_capital)
            gate = self.gatekeeper.check_all(
                symbol=symbol,
                tick=tick,
                now_utc=now_utc,
                config=self.config,
                events=events,
                free_margin=wallet.free_margin_in_pool,
                required_margin=plan.required_margin,
                open_positions_for_pair=open_by_pair.get(symbol, 0),
            )
            if not gate.passed:
                rec = DecisionAuditRecord(
                    bot_id=self.config.bot_id,
                    symbol=symbol,
                    bot_state=self.fsm.state,
                    decision=gate.blocked_decision or DecisionType.SKIP_NO_SIGNAL,
                    reason=gate.reason,
                    indicators_snapshot=signal.indicators_snapshot,
                    timestamp=now_utc,
                )
                self.audit_logger.log(rec)
                cycle_decisions.append(rec)
                continue

            # Reserve margin -> place order -> settle or rollback margin on error
            idem_key = f"{self.config.bot_id}:{symbol}:{now_utc.isoformat()}:{uuid.uuid4().hex[:6]}"
            try:
                self.wallet_service.lock_margin(
                    self.config.wallet_id, idem_key, plan.required_margin, f"lock:{idem_key}"
                )
                order_req = OrderRequest(
                    bot_id=self.config.bot_id,
                    magic_number=self.config.magic_number,
                    idempotency_key=idem_key,
                    symbol=symbol,
                    side=signal.side,
                    lot_size=plan.lot_size,
                    stop_loss=plan.stop_loss,
                    take_profit=plan.take_profit,
                    margin_locked=plan.required_margin,
                    tick=tick,
                )
                order_res = self.retry_executor.run(
                    f"place_order:{symbol}", lambda req=order_req: self.broker.place_order(req)
                )
                open_by_pair[symbol] = open_by_pair.get(symbol, 0) + 1
                self._notify(
                    "INFO",
                    f"Opened {signal.side.value} {symbol}",
                    f"{plan.lot_size} lots @ {order_res.fill_price} (SL={plan.stop_loss}, TP={plan.take_profit})",
                )
                rec = DecisionAuditRecord(
                    bot_id=self.config.bot_id,
                    symbol=symbol,
                    bot_state=self.fsm.state,
                    decision=signal.decision,
                    reason=signal.reason,
                    indicators_snapshot=signal.indicators_snapshot,
                    trade_id=order_res.position.trade_id,
                    timestamp=now_utc,
                )
            except (BrokerError, InsufficientFundsError) as exc:
                # Release margin if broker failed after lock
                self.wallet_service.release_margin_and_settle_pnl(
                    self.config.wallet_id, idem_key, plan.required_margin, Decimal("0"), f"rollback:{idem_key}"
                )
                rec = DecisionAuditRecord(
                    bot_id=self.config.bot_id,
                    symbol=symbol,
                    bot_state=self.fsm.state,
                    decision=DecisionType.BLOCKED_MARGIN if isinstance(exc, InsufficientFundsError) else DecisionType.BLOCKED_STATE,
                    reason=f"Order execution failed: {exc}",
                    indicators_snapshot=signal.indicators_snapshot,
                    timestamp=now_utc,
                )
            self.audit_logger.log(rec)
            cycle_decisions.append(rec)

        return cycle_decisions

    def _manage_open_positions(
        self,
        positions: list[TradePosition],
        ticks: dict[str, PriceTick],
    ) -> tuple[list[TradePosition], set[str]]:
        remaining: list[TradePosition] = []
        closed_symbols: set[str] = set()
        for pos in positions:
            tick = ticks.get(pos.symbol)
            if tick is None:
                remaining.append(pos)
                continue
            action = self.trade_manager.evaluate_position(pos, tick, self.config)
            if action.action in {"CLOSE_SL", "CLOSE_TP"}:
                self._close_and_settle(pos, tick, reason=action.action)
                closed_symbols.add(pos.symbol)
            elif action.action == "MOVE_SL" and action.new_stop_loss is not None:
                is_be = "Break-Even" in action.reason
                self.retry_executor.run(
                    f"modify_sl:{pos.broker_order_id}",
                    lambda p=pos, sl=action.new_stop_loss, be=is_be: self.broker.modify_stop_loss(
                        p.broker_order_id, sl, is_breakeven=be
                    ),
                )
                remaining.append(pos)
            else:
                remaining.append(pos)
        return remaining, closed_symbols

    def _close_and_settle(self, pos: TradePosition, tick: PriceTick, reason: str) -> TradePosition:
        closed = self.retry_executor.run(
            f"close_position:{pos.broker_order_id}",
            lambda: self.broker.close_position(pos.broker_order_id, tick, reason),
        )
        self.wallet_service.release_margin_and_settle_pnl(
            self.config.wallet_id,
            closed.trade_id,
            closed.margin_locked,
            closed.realized_pnl,
            f"settle:{closed.trade_id}",
        )
        self.drawdown_guard.record_realized_pnl(closed.realized_pnl)
        self._notify(
            "INFO",
            f"Closed {closed.side.value} {closed.symbol} ({reason})",
            f"Realized PnL: {closed.realized_pnl} USD",
        )
        return closed

    def _notify(self, severity: str, title: str, message: str) -> None:
        self.notifier.notify(
            NotificationEvent(
                user_id=self.config.user_id,
                bot_id=self.config.bot_id,
                severity=severity,
                title=title,
                message=message,
            )
        )
