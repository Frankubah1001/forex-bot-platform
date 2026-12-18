from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from forex_bot.shared.models import DecisionAuditRecord


class DecisionAuditLogger:
    """Append-only audit trail recording every BUY, SELL, HOLD, or BLOCKED decision with indicator context."""

    def __init__(self) -> None:
        self.records: list[DecisionAuditRecord] = []

    def log(self, record: DecisionAuditRecord) -> None:
        self.records.append(record)

    def latest(self, limit: int = 20) -> list[DecisionAuditRecord]:
        return self.records[-limit:]


@dataclass(frozen=True)
class NotificationEvent:
    user_id: str
    bot_id: str
    severity: str  # "INFO", "WARNING", "CRITICAL"
    title: str
    message: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class NotificationDispatcher:
    """Publishes trade fills, news pauses, and risk-limit alerts to email/SMS/Telegram/WhatsApp."""

    def __init__(self) -> None:
        self.sent: list[NotificationEvent] = []
        self._subscribers: list[Callable[[NotificationEvent], None]] = []

    def subscribe(self, handler: Callable[[NotificationEvent], None]) -> None:
        self._subscribers.append(handler)

    def notify(self, event: NotificationEvent) -> None:
        self.sent.append(event)
        for handler in self._subscribers:
            handler(event)
