from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

from forex_bot.execution.base_broker import BrokerAdapter, BrokerError, OrderRequest, OrderResult
from forex_bot.shared.models import (
    PriceTick,
    TradePosition,
    TradeSide,
    TradeStatus,
    pip_size,
    pip_value_usd_per_lot,
)


class PaperBrokerAdapter(BrokerAdapter):
    """Realistic in-memory paper-trading broker supporting spread fills, magic numbers, and PnL."""

    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self._positions: dict[str, TradePosition] = {}
        self._idempotency_map: dict[str, OrderResult] = {}

    def _ensure_connected(self) -> None:
        if not self.connected:
            raise BrokerError("Simulated broker connection lost.", retryable=True)

    def place_order(self, request: OrderRequest) -> OrderResult:
        self._ensure_connected()
        if request.idempotency_key in self._idempotency_map:
            return self._idempotency_map[request.idempotency_key]

        fill_price = request.tick.ask if request.side == TradeSide.BUY else request.tick.bid
        broker_order_id = f"PAPER-{uuid.uuid4().hex[:10].upper()}"
        pos = TradePosition(
            trade_id=str(uuid.uuid4()),
            bot_id=request.bot_id,
            magic_number=request.magic_number,
            idempotency_key=request.idempotency_key,
            symbol=request.symbol,
            side=request.side,
            lot_size=request.lot_size,
            entry_price=fill_price,
            stop_loss=request.stop_loss,
            take_profit=request.take_profit,
            margin_locked=request.margin_locked,
            broker_order_id=broker_order_id,
            status=TradeStatus.OPEN,
            spread_pips_at_entry=request.tick.spread_pips,
        )
        self._positions[broker_order_id] = pos
        result = OrderResult(broker_order_id=broker_order_id, fill_price=fill_price, position=pos)
        self._idempotency_map[request.idempotency_key] = result
        return result

    def modify_stop_loss(self, broker_order_id: str, new_stop_loss: float, is_breakeven: bool = False) -> None:
        self._ensure_connected()
        pos = self._positions[broker_order_id]
        if pos.status != TradeStatus.OPEN:
            return
        pos.stop_loss = new_stop_loss
        if is_breakeven:
            pos.breakeven_applied = True

    def compute_floating_pnl(self, position: TradePosition, tick: PriceTick) -> Decimal:
        p_size = pip_size(position.symbol)
        close_ref = tick.bid if position.side == TradeSide.BUY else tick.ask
        pips = (close_ref - position.entry_price) / p_size
        if position.side == TradeSide.SELL:
            pips = -pips
        usd_per_pip = pip_value_usd_per_lot(position.symbol, price=tick.mid) * position.lot_size
        pnl = Decimal(str(pips * usd_per_pip)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return pnl

    def close_position(self, broker_order_id: str, tick: PriceTick, reason: str) -> TradePosition:
        self._ensure_connected()
        pos = self._positions[broker_order_id]
        if pos.status == TradeStatus.CLOSED:
            return pos

        exit_price = tick.bid if pos.side == TradeSide.BUY else tick.ask
        pos.exit_price = exit_price
        pos.realized_pnl = self.compute_floating_pnl(pos, tick)
        pos.status = TradeStatus.CLOSED
        pos.close_reason = reason
        pos.closed_at = datetime.now(timezone.utc)
        return pos

    def list_open_positions(self, magic_number: int) -> list[TradePosition]:
        self._ensure_connected()
        return [
            p
            for p in self._positions.values()
            if p.status == TradeStatus.OPEN and p.magic_number == magic_number
        ]

    def health_check(self) -> bool:
        return self.connected
