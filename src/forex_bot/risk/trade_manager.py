from __future__ import annotations

from dataclasses import dataclass

from forex_bot.shared.models import BotConfig, PriceTick, TradePosition, TradeSide, pip_size


@dataclass(frozen=True)
class TradeAction:
    action: str  # "NONE", "CLOSE_SL", "CLOSE_TP", "MOVE_SL"
    new_stop_loss: float | None = None
    close_price: float | None = None
    reason: str = ""


class TradeManager:
    """Monitors open positions for SL/TP hits, Break-Even shift, and Trailing Stop updates."""

    def evaluate_position(
        self,
        pos: TradePosition,
        tick: PriceTick,
        config: BotConfig,
    ) -> TradeAction:
        p_size = pip_size(pos.symbol)

        if pos.side == TradeSide.BUY:
            exit_price = tick.bid
            if exit_price <= pos.stop_loss:
                return TradeAction("CLOSE_SL", close_price=exit_price, reason="Stop-Loss hit.")
            if exit_price >= pos.take_profit:
                return TradeAction("CLOSE_TP", close_price=exit_price, reason="Take-Profit hit.")

            profit_pips = (exit_price - pos.entry_price) / p_size
            # Break-even shift
            if not pos.breakeven_applied and profit_pips >= config.breakeven_trigger_pips:
                be_sl = round(pos.entry_price, 6)
                if be_sl > pos.stop_loss:
                    return TradeAction("MOVE_SL", new_stop_loss=be_sl, reason="Moved SL to Break-Even.")

            # Trailing stop
            if config.trailing_stop_pips > 0 and profit_pips > config.trailing_stop_pips:
                candidate_sl = round(exit_price - (config.trailing_stop_pips * p_size), 6)
                if candidate_sl > pos.stop_loss + (0.5 * p_size):
                    return TradeAction("MOVE_SL", new_stop_loss=candidate_sl, reason="Trailing stop tightened.")

        else:  # SELL
            exit_price = tick.ask
            if exit_price >= pos.stop_loss:
                return TradeAction("CLOSE_SL", close_price=exit_price, reason="Stop-Loss hit.")
            if exit_price <= pos.take_profit:
                return TradeAction("CLOSE_TP", close_price=exit_price, reason="Take-Profit hit.")

            profit_pips = (pos.entry_price - exit_price) / p_size
            if not pos.breakeven_applied and profit_pips >= config.breakeven_trigger_pips:
                be_sl = round(pos.entry_price, 6)
                if be_sl < pos.stop_loss:
                    return TradeAction("MOVE_SL", new_stop_loss=be_sl, reason="Moved SL to Break-Even.")

            if config.trailing_stop_pips > 0 and profit_pips > config.trailing_stop_pips:
                candidate_sl = round(exit_price + (config.trailing_stop_pips * p_size), 6)
                if candidate_sl < pos.stop_loss - (0.5 * p_size):
                    return TradeAction("MOVE_SL", new_stop_loss=candidate_sl, reason="Trailing stop tightened.")

        return TradeAction("NONE")
