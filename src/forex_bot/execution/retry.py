from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, TypeVar

from forex_bot.execution.base_broker import BrokerError

T = TypeVar("T")


@dataclass(frozen=True)
class DeadLetterRecord:
    operation: str
    error: str
    attempts: int
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class RetryExecutor:
    """Executes broker operations with exponential backoff and dead-letter logging."""

    def __init__(
        self,
        max_attempts: int = 3,
        base_delay_seconds: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.max_attempts = max_attempts
        self.base_delay_seconds = base_delay_seconds
        self.sleep_fn = sleep_fn
        self.dead_letters: list[DeadLetterRecord] = []

    def run(self, operation_name: str, fn: Callable[[], T]) -> T:
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return fn()
            except BrokerError as exc:
                last_exc = exc
                if not exc.retryable or attempt == self.max_attempts:
                    self.dead_letters.append(
                        DeadLetterRecord(operation=operation_name, error=str(exc), attempts=attempt)
                    )
                    raise
                delay = self.base_delay_seconds * (2 ** (attempt - 1))
                self.sleep_fn(delay)
        assert last_exc is not None
        raise last_exc
