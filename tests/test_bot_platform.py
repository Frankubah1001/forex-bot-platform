from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from forex_bot.analysis.currency_strength import CurrencyStrengthMeter
from forex_bot.analysis.support_resistance import SupportResistanceDetector
from forex_bot.analysis.technicals import analyze_technicals
from forex_bot.core.engine import TradingEngine
from forex_bot.execution.base_broker import BrokerError
from forex_bot.execution.paper_adapter import PaperBrokerAdapter
from forex_bot.execution.retry import RetryExecutor
from forex_bot.shared.models import (
    BotConfig,
    BotState,
    Candle,
    DecisionType,
    EconomicEvent,
    EventImpact,
    LotTier,
    PriceTick,
    SentimentSnapshot,
    TradeSide,
    TrendState,
    validate_currency_pair,
)
from forex_bot.wallet.ledger import InsufficientFundsError, WalletLedgerService


def _make_trending_candles(
    symbol: str,
    start_price: float,
    step: float,
    count: int = 50,
    spread: float = 0.0008,
) -> list[Candle]:
    base_time = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc) - timedelta(hours=count)
    candles: list[Candle] = []
    price = start_price
    for i in range(count):
        o = price
        c = price + step
        h = max(o, c) + spread
        l = min(o, c) - spread
        candles.append(
            Candle(
                symbol=symbol,
                timeframe="H1",
                open_time=base_time + timedelta(hours=i),
                open=round(o, 6),
                high=round(h, 6),
                low=round(l, 6),
                close=round(c, 6),
                volume=1000.0,
            )
        )
        price = c
    return candles


def _make_sideways_candles(symbol: str, mid: float = 1.1000, count: int = 50) -> list[Candle]:
    base_time = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc) - timedelta(hours=count)
    candles: list[Candle] = []
    for i in range(count):
        offset = 0.0004 if i % 2 == 0 else -0.0004
        o = mid + offset
        c = mid - offset
        candles.append(
            Candle(
                symbol=symbol,
                timeframe="H1",
                open_time=base_time + timedelta(hours=i),
                open=o,
                high=mid + 0.0007,
                low=mid - 0.0007,
                close=c,
            )
        )
    return candles


class TestForexBotPlatform(unittest.TestCase):
    def _setup_engine(self, **config_overrides) -> tuple[TradingEngine, PaperBrokerAdapter, WalletLedgerService, str]:
        wallet_svc = WalletLedgerService()
        wallet = wallet_svc.create_wallet(user_id="user-1")
        wallet_svc.deposit(wallet.wallet_id, Decimal("2000.00"), "paystack-ref-1", "dep-1")
        wallet_svc.allocate_to_bot(wallet.wallet_id, "bot-1", Decimal("500.00"), "alloc-1")

        params = dict(
            bot_id="bot-1",
            user_id="user-1",
            wallet_id=wallet.wallet_id,
            magic_number=10001,
            allocated_capital=Decimal("500.00"),
            target_pairs=["EUR/USD"],
            lot_tier=LotTier.MICRO,
            risk_per_trade_pct=0.02,
            max_daily_drawdown_pct=0.05,
            sl_pips=25.0,
            tp_pips=50.0,
            breakeven_trigger_pips=15.0,
            trailing_stop_pips=15.0,
            max_spread_pips=2.5,
            news_blackout_minutes=30,
            session_start_utc=7,
            session_end_utc=20,
        )
        params.update(config_overrides)
        cfg = BotConfig(**params)
        broker = PaperBrokerAdapter()
        engine = TradingEngine(config=cfg, broker=broker, wallet_service=wallet_svc)
        return engine, broker, wallet_svc, wallet.wallet_id

    def test_currency_allowlist_rejects_opaque_currencies(self) -> None:
        self.assertEqual(validate_currency_pair("eur/usd"), "EUR/USD")
        self.assertEqual(validate_currency_pair("GBP_JPY"), "GBP/JPY")
        with self.assertRaises(ValueError):
            validate_currency_pair("USD/CNY")
        with self.assertRaises(ValueError):
            validate_currency_pair("USD/USD")

    def test_wallet_ledger_prevents_withdrawing_allocated_or_locked_funds(self) -> None:
        svc = WalletLedgerService()
        w = svc.create_wallet("u1")
        svc.deposit(w.wallet_id, Decimal("2000"), "ref1", "idem1")
        # Idempotent replay does not double credit
        self.assertIsNone(svc.deposit(w.wallet_id, Decimal("2000"), "ref1", "idem1"))
        self.assertEqual(w.total_balance, Decimal("2000"))

        svc.allocate_to_bot(w.wallet_id, "bot-1", Decimal("500"), "alloc1")
        self.assertEqual(w.available_for_withdrawal, Decimal("1500"))

        with self.assertRaises(InsufficientFundsError):
            svc.withdraw(w.wallet_id, Decimal("1600"), "wd1", "wd-idem-1")

        svc.withdraw(w.wallet_id, Decimal("1500"), "wd2", "wd-idem-2")
        self.assertEqual(w.total_balance, Decimal("500"))
        self.assertEqual(w.available_for_withdrawal, Decimal("0"))

    def test_technical_trend_and_support_resistance(self) -> None:
        up = _make_trending_candles("EUR/USD", 1.0800, 0.0005, count=50)
        self.assertEqual(analyze_technicals(up).trend_state, TrendState.UPTREND)

        down = _make_trending_candles("EUR/USD", 1.1200, -0.0005, count=50)
        self.assertEqual(analyze_technicals(down).trend_state, TrendState.DOWNTREND)

        flat = _make_sideways_candles("EUR/USD", 1.1000, count=50)
        self.assertEqual(analyze_technicals(flat).trend_state, TrendState.SIDEWAYS)

        # Build explicit double-bottom floor around 1.0950 and double-top ceiling around 1.1050
        t0 = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
        pattern = [1.1000, 1.0980, 1.0950, 1.0985, 1.1020, 1.1050, 1.1020, 1.0980, 1.0952, 1.0990, 1.1030, 1.1051, 1.1010, 1.0990]
        sr_candles = [
            Candle("EUR/USD", "H1", t0 + timedelta(hours=i), p, p + 0.0002, p - 0.0002, p)
            for i, p in enumerate(pattern)
        ]
        detector = SupportResistanceDetector(min_touches=2, zone_tolerance_pips=8.0, swing_window=1)
        supports, resistances = detector.detect(sr_candles)
        self.assertTrue(any(abs(z.price - 1.0950) < 0.0010 and z.touches >= 2 for z in supports))
        self.assertTrue(any(abs(z.price - 1.1050) < 0.0010 and z.touches >= 2 for z in resistances))

    def test_currency_strength_meter(self) -> None:
        meter = CurrencyStrengthMeter(lookback_candles=10)
        candles = {
            "EUR/USD": _make_trending_candles("EUR/USD", 1.0800, 0.0010, count=20),
            "GBP/USD": _make_trending_candles("GBP/USD", 1.2500, -0.0010, count=20),
        }
        scores = meter.compute_scores(candles)
        self.assertGreater(scores["EUR"], scores["GBP"])
        self.assertEqual(meter.pair_bias("EUR/GBP", scores), TradeSide.BUY)

    def test_end_to_end_buy_breakeven_tp_and_wallet_settlement(self) -> None:
        engine, broker, wallet_svc, wid = self._setup_engine()
        engine.start()
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

        candles = {"EUR/USD": _make_trending_candles("EUR/USD", 1.0800, 0.0006, count=50)}
        last_close = candles["EUR/USD"][-1].close
        entry_tick = PriceTick("EUR/USD", bid=last_close, ask=round(last_close + 0.0001, 6), timestamp=now)
        sentiments = {"EUR/USD": SentimentSnapshot("EUR/USD", long_pct=72.0, short_pct=28.0)}

        decisions = engine.step(now, {"EUR/USD": entry_tick}, candles, events=[], sentiments=sentiments)
        self.assertEqual(decisions[0].decision, DecisionType.BUY)
        open_pos = broker.list_open_positions(engine.config.magic_number)
        self.assertEqual(len(open_pos), 1)
        pos = open_pos[0]
        self.assertGreater(wallet_svc.get_wallet(wid).locked_margin, Decimal("0"))

        # Move price +16 pips -> should shift SL to Break-Even
        be_tick = PriceTick("EUR/USD", bid=round(pos.entry_price + 0.0016, 6), ask=round(pos.entry_price + 0.0017, 6))
        engine.step(now + timedelta(minutes=15), {"EUR/USD": be_tick}, candles, events=[], sentiments=sentiments)
        self.assertTrue(pos.breakeven_applied)
        self.assertAlmostEqual(pos.stop_loss, pos.entry_price, places=5)

        # Move price to TP -> closes trade, releases margin, credits positive PnL
        tp_tick = PriceTick("EUR/USD", bid=round(pos.take_profit + 0.0001, 6), ask=round(pos.take_profit + 0.0002, 6))
        engine.step(now + timedelta(minutes=30), {"EUR/USD": tp_tick}, candles, events=[], sentiments=sentiments)

        self.assertEqual(len(broker.list_open_positions(engine.config.magic_number)), 0)
        wallet = wallet_svc.get_wallet(wid)
        self.assertEqual(wallet.locked_margin, Decimal("0"))
        self.assertGreater(wallet.total_balance, Decimal("2000.00"))
        self.assertGreater(len(engine.audit_logger.records), 0)

    def test_news_blackout_pauses_entries(self) -> None:
        engine, broker, _, _ = self._setup_engine()
        engine.start()
        now = datetime(2026, 12, 18, 13, 15, tzinfo=timezone.utc)
        nfp_event = EconomicEvent(
            event_id="nfp-dec",
            currency="USD",
            title="Non-Farm Employment Change (NFP)",
            impact=EventImpact.HIGH,
            scheduled_at_utc=datetime(2026, 12, 18, 13, 30, tzinfo=timezone.utc),
        )
        candles = {"EUR/USD": _make_trending_candles("EUR/USD", 1.0800, 0.0006, count=50)}
        tick = PriceTick("EUR/USD", bid=1.1100, ask=1.1101, timestamp=now)
        sentiments = {"EUR/USD": SentimentSnapshot("EUR/USD", long_pct=75.0, short_pct=25.0)}

        decisions = engine.step(now, {"EUR/USD": tick}, candles, events=[nfp_event], sentiments=sentiments)
        self.assertEqual(engine.state, BotState.PAUSED_NEWS)
        self.assertEqual(decisions[0].decision, DecisionType.BLOCKED_NEWS)
        self.assertEqual(len(broker.list_open_positions(engine.config.magic_number)), 0)

    def test_wide_spread_and_outside_session_are_blocked(self) -> None:
        engine, _, _, _ = self._setup_engine(max_spread_pips=2.0)
        engine.start()
        candles = {"EUR/USD": _make_trending_candles("EUR/USD", 1.0800, 0.0006, count=50)}
        sentiments = {"EUR/USD": SentimentSnapshot("EUR/USD", long_pct=75.0, short_pct=25.0)}

        # Wide 5-pip spread during active session -> blocked
        in_session = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        wide_tick = PriceTick("EUR/USD", bid=1.1100, ask=1.1105, timestamp=in_session)
        decisions = engine.step(in_session, {"EUR/USD": wide_tick}, candles, sentiments=sentiments)
        self.assertEqual(decisions[0].decision, DecisionType.BLOCKED_SPREAD)

        # Outside session (22:00 UTC) -> PAUSED_SESSION
        off_session = datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc)
        tight_tick = PriceTick("EUR/USD", bid=1.1100, ask=1.1101, timestamp=off_session)
        decisions = engine.step(off_session, {"EUR/USD": tight_tick}, candles, sentiments=sentiments)
        self.assertEqual(engine.state, BotState.PAUSED_SESSION)
        self.assertEqual(decisions[0].decision, DecisionType.BLOCKED_SESSION)

    def test_drawdown_kill_switch_and_emergency_stop(self) -> None:
        # 1) Daily drawdown circuit breaker (-5% of $500 = -$25)
        engine, broker, wallet_svc, wid = self._setup_engine(sl_pips=100.0, lot_tier=LotTier.MINI)
        engine.start()
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        candles = {"EUR/USD": _make_trending_candles("EUR/USD", 1.0800, 0.0006, count=50)}
        sentiments = {"EUR/USD": SentimentSnapshot("EUR/USD", long_pct=75.0, short_pct=25.0)}

        entry_tick = PriceTick("EUR/USD", bid=1.1100, ask=1.1101, timestamp=now)
        engine.step(now, {"EUR/USD": entry_tick}, candles, sentiments=sentiments)
        self.assertEqual(len(broker.list_open_positions(engine.config.magic_number)), 1)

        # Drop 30 pips on 0.10 lot (~-$30 > -$25 max daily loss) -> triggers STOPPED_RISK_LIMIT
        crash_tick = PriceTick("EUR/USD", bid=1.1070, ask=1.1071, timestamp=now + timedelta(minutes=5))
        decisions = engine.step(now + timedelta(minutes=5), {"EUR/USD": crash_tick}, candles, sentiments=sentiments)
        self.assertEqual(engine.state, BotState.STOPPED_RISK_LIMIT)
        self.assertEqual(decisions[0].decision, DecisionType.BLOCKED_DRAWDOWN)
        self.assertEqual(len(broker.list_open_positions(engine.config.magic_number)), 0)
        self.assertEqual(wallet_svc.get_wallet(wid).locked_margin, Decimal("0"))

        # 2) Emergency Stop ("Panic Button") vs Graceful Pause
        engine2, broker2, wallet_svc2, wid2 = self._setup_engine()
        engine2.start()
        engine2.step(now, {"EUR/USD": entry_tick}, candles, sentiments=sentiments)
        self.assertEqual(len(broker2.list_open_positions(engine2.config.magic_number)), 1)

        engine2.graceful_pause()
        self.assertEqual(engine2.state, BotState.PAUSED_GRACEFUL)
        # Position remains open during graceful pause
        self.assertEqual(len(broker2.list_open_positions(engine2.config.magic_number)), 1)

        closed = engine2.emergency_stop({"EUR/USD": entry_tick})
        self.assertEqual(len(closed), 1)
        self.assertEqual(engine2.state, BotState.IDLE)
        self.assertEqual(wallet_svc2.get_wallet(wid2).locked_margin, Decimal("0"))

    def test_broker_disconnect_recovery_and_retry_dead_letter(self) -> None:
        engine, broker, _, _ = self._setup_engine()
        engine.start()
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        candles = {"EUR/USD": _make_sideways_candles("EUR/USD")}
        tick = PriceTick("EUR/USD", bid=1.1000, ask=1.1001, timestamp=now)

        broker.connected = False
        engine.step(now, {"EUR/USD": tick}, candles)
        self.assertEqual(engine.state, BotState.ERROR_DISCONNECTED)

        broker.connected = True
        engine.step(now + timedelta(minutes=1), {"EUR/USD": tick}, candles)
        self.assertEqual(engine.state, BotState.ACTIVE)

        retry = RetryExecutor(max_attempts=3, base_delay_seconds=0.01, sleep_fn=lambda _: None)
        with self.assertRaises(BrokerError):
            retry.run("failing_op", lambda: (_ for _ in ()).throw(BrokerError("Timeout", retryable=True)))
        self.assertEqual(len(retry.dead_letters), 1)
        self.assertEqual(retry.dead_letters[0].attempts, 3)


if __name__ == "__main__":
    unittest.main()
