from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from forex_bot.shared.models import BotState


class InvalidStateTransitionError(Exception):
    """Raised when an illegal BotState transition is attempted."""


ALLOWED_TRANSITIONS: dict[BotState, frozenset[BotState]] = {
    BotState.IDLE: frozenset({BotState.ACTIVE}),
    BotState.ACTIVE: frozenset(
        {
            BotState.IDLE,
            BotState.PAUSED_GRACEFUL,
            BotState.PAUSED_NEWS,
            BotState.PAUSED_SESSION,
            BotState.STOPPED_RISK_LIMIT,
            BotState.EMERGENCY_CLOSING,
            BotState.ERROR_DISCONNECTED,
        }
    ),
    BotState.PAUSED_GRACEFUL: frozenset(
        {
            BotState.ACTIVE,
            BotState.IDLE,
            BotState.STOPPED_RISK_LIMIT,
            BotState.EMERGENCY_CLOSING,
            BotState.ERROR_DISCONNECTED,
        }
    ),
    BotState.PAUSED_NEWS: frozenset(
        {
            BotState.ACTIVE,
            BotState.PAUSED_GRACEFUL,
            BotState.PAUSED_SESSION,
            BotState.STOPPED_RISK_LIMIT,
            BotState.EMERGENCY_CLOSING,
            BotState.ERROR_DISCONNECTED,
        }
    ),
    BotState.PAUSED_SESSION: frozenset(
        {
            BotState.ACTIVE,
            BotState.PAUSED_GRACEFUL,
            BotState.PAUSED_NEWS,
            BotState.STOPPED_RISK_LIMIT,
            BotState.EMERGENCY_CLOSING,
            BotState.ERROR_DISCONNECTED,
        }
    ),
    BotState.STOPPED_RISK_LIMIT: frozenset({BotState.IDLE, BotState.EMERGENCY_CLOSING}),
    BotState.EMERGENCY_CLOSING: frozenset({BotState.IDLE, BotState.ERROR_DISCONNECTED}),
    BotState.ERROR_DISCONNECTED: frozenset(
        {BotState.ACTIVE, BotState.PAUSED_GRACEFUL, BotState.IDLE, BotState.EMERGENCY_CLOSING}
    ),
}


@dataclass(frozen=True)
class StateTransitionEvent:
    from_state: BotState
    to_state: BotState
    reason: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class BotStateMachine:
    """Enforces explicit lifecycle transitions for a trading bot instance."""

    def __init__(self, initial_state: BotState = BotState.IDLE) -> None:
        self.state: BotState = initial_state
        self.history: list[StateTransitionEvent] = []

    def transition(self, target: BotState, reason: str) -> StateTransitionEvent | None:
        if target == self.state:
            return None
        if target not in ALLOWED_TRANSITIONS[self.state]:
            raise InvalidStateTransitionError(
                f"Cannot transition bot from {self.state.value} to {target.value} (reason: {reason})."
            )
        event = StateTransitionEvent(from_state=self.state, to_state=target, reason=reason)
        self.state = target
        self.history.append(event)
        return event

    @property
    def allows_new_entries(self) -> bool:
        return self.state == BotState.ACTIVE

    @property
    def monitors_open_positions(self) -> bool:
        return self.state in {
            BotState.ACTIVE,
            BotState.PAUSED_GRACEFUL,
            BotState.PAUSED_NEWS,
            BotState.PAUSED_SESSION,
            BotState.EMERGENCY_CLOSING,
        }
