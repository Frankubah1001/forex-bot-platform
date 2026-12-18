from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal


class DrawdownGuard:
    """Tracks daily PnL and fires a global circuit breaker if max daily drawdown is breached."""

    def __init__(self, starting_day_capital: Decimal, max_daily_drawdown_pct: float) -> None:
        self.starting_day_capital = starting_day_capital
        self.max_daily_drawdown_pct = max_daily_drawdown_pct
        self.daily_realized_pnl: Decimal = Decimal("0")
        self._current_day: date | None = None

    def maybe_reset_day(self, now_utc: datetime, current_capital: Decimal) -> None:
        today = now_utc.date()
        if self._current_day != today:
            self._current_day = today
            self.starting_day_capital = current_capital
            self.daily_realized_pnl = Decimal("0")

    def sync_capital(self, current_capital: Decimal) -> None:
        if current_capital > self.starting_day_capital:
            self.starting_day_capital = current_capital

    def record_realized_pnl(self, pnl: Decimal) -> None:
        self.daily_realized_pnl += pnl

    def is_breached(self, floating_pnl: Decimal = Decimal("0")) -> tuple[bool, Decimal]:
        total_daily_pnl = self.daily_realized_pnl + floating_pnl
        if self.starting_day_capital <= 0:
            return False, total_daily_pnl
        max_loss = -(self.starting_day_capital * Decimal(str(self.max_daily_drawdown_pct)))
        return total_daily_pnl <= max_loss, total_daily_pnl
