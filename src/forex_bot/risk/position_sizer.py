from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from forex_bot.shared.models import BotConfig, PriceTick, TradeSide, pip_size, pip_value_usd_per_lot


@dataclass(frozen=True)
class PositionPlan:
    lot_size: float
    entry_price: float
    stop_loss: float
    take_profit: float
    required_margin: Decimal
    risk_amount_usd: Decimal


class PositionSizer:
    """Computes risk-capped lot size, broker SL/TP prices, and required margin."""

    STANDARD_LOT_UNITS = 100_000.0

    def estimate_margin(self, lot_size: float, leverage: float) -> Decimal:
        notional_usd = lot_size * self.STANDARD_LOT_UNITS
        margin = Decimal(str(notional_usd / max(leverage, 1.0)))
        return margin.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def build_plan(
        self,
        symbol: str,
        side: TradeSide,
        tick: PriceTick,
        config: BotConfig,
        current_pool_equity: Decimal,
    ) -> PositionPlan:
        risk_usd = float(current_pool_equity) * config.risk_per_trade_pct
        pip_val_per_lot = pip_value_usd_per_lot(symbol, price=tick.mid)
        risk_per_lot = config.sl_pips * pip_val_per_lot

        raw_lots = risk_usd / risk_per_lot if risk_per_lot > 0 else config.lot_tier.base_lot_size
        # Clamp within user's configured tier while respecting 0.01 lot step
        clamped_lots = max(config.lot_tier.base_lot_size, min(raw_lots, config.lot_tier.max_lot_size))
        lot_size = max(0.01, round(clamped_lots, 2))

        entry = tick.ask if side == TradeSide.BUY else tick.bid
        p_size = pip_size(symbol)
        if side == TradeSide.BUY:
            sl = round(entry - (config.sl_pips * p_size), 6)
            tp = round(entry + (config.tp_pips * p_size), 6)
        else:
            sl = round(entry + (config.sl_pips * p_size), 6)
            tp = round(entry - (config.tp_pips * p_size), 6)

        required_margin = self.estimate_margin(lot_size, config.leverage)
        return PositionPlan(
            lot_size=lot_size,
            entry_price=entry,
            stop_loss=sl,
            take_profit=tp,
            required_margin=required_margin,
            risk_amount_usd=Decimal(str(round(risk_usd, 2))),
        )
