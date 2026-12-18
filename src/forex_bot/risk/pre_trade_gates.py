from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from forex_bot.shared.models import (
    BotConfig,
    DecisionType,
    EconomicEvent,
    EventImpact,
    PriceTick,
    split_pair,
)


@dataclass(frozen=True)
class GateCheckResult:
    passed: bool
    blocked_decision: DecisionType | None = None
    reason: str = "All pre-trade guardrails passed."


class PreTradeGatekeeper:
    """Runs hard programmatic safety gates before any trade is allowed."""

    def is_within_session(self, now_utc: datetime, config: BotConfig) -> bool:
        hour = now_utc.hour
        if config.session_start_utc <= config.session_end_utc:
            return config.session_start_utc <= hour < config.session_end_utc
        # Overnight wrap (e.g. 22 -> 06)
        return hour >= config.session_start_utc or hour < config.session_end_utc

    def find_active_news_blackout(
        self,
        symbol: str,
        now_utc: datetime,
        events: list[EconomicEvent],
        blackout_minutes: int,
    ) -> EconomicEvent | None:
        if blackout_minutes <= 0:
            return None
        base, quote = split_pair(symbol)
        affected = {base, quote}
        window = timedelta(minutes=blackout_minutes)
        for ev in events:
            if ev.impact != EventImpact.HIGH:
                continue
            if ev.currency.upper() not in affected:
                continue
            if abs(ev.scheduled_at_utc - now_utc) <= window:
                return ev
        return None

    def check_all(
        self,
        symbol: str,
        tick: PriceTick,
        now_utc: datetime,
        config: BotConfig,
        events: list[EconomicEvent],
        free_margin: Decimal,
        required_margin: Decimal,
        open_positions_for_pair: int,
    ) -> GateCheckResult:
        if open_positions_for_pair >= config.max_open_positions_per_pair:
            return GateCheckResult(
                passed=False,
                blocked_decision=DecisionType.BLOCKED_MAX_POSITIONS,
                reason=f"Max open positions ({config.max_open_positions_per_pair}) already active for {symbol}.",
            )

        if not self.is_within_session(now_utc, config):
            return GateCheckResult(
                passed=False,
                blocked_decision=DecisionType.BLOCKED_SESSION,
                reason=(
                    f"Outside trading session ({config.session_start_utc:02d}:00-"
                    f"{config.session_end_utc:02d}:00 UTC; now={now_utc.hour:02d}:00 UTC)."
                ),
            )

        blocking_event = self.find_active_news_blackout(symbol, now_utc, events, config.news_blackout_minutes)
        if blocking_event is not None:
            return GateCheckResult(
                passed=False,
                blocked_decision=DecisionType.BLOCKED_NEWS,
                reason=(
                    f"News blackout active for {blocking_event.currency} '{blocking_event.title}' "
                    f"at {blocking_event.scheduled_at_utc.isoformat()}."
                ),
            )

        if tick.spread_pips > config.max_spread_pips:
            return GateCheckResult(
                passed=False,
                blocked_decision=DecisionType.BLOCKED_SPREAD,
                reason=f"Spread {tick.spread_pips:.2f} pips exceeds tolerance {config.max_spread_pips:.2f} pips.",
            )

        if required_margin > free_margin:
            return GateCheckResult(
                passed=False,
                blocked_decision=DecisionType.BLOCKED_MARGIN,
                reason=f"Insufficient free margin: required {required_margin}, available {free_margin}.",
            )

        return GateCheckResult(passed=True)
