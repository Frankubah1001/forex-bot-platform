from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal

from forex_bot.shared.models import PriceTick, TradePosition, TradeSide


class BrokerError(Exception):
    """Raised on transient or terminal broker API errors (timeout, requote, insufficient margin)."""

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class OrderRequest:
    bot_id: str
    magic_number: int
    idempotency_key: str
    symbol: str
    side: TradeSide
    lot_size: float
    stop_loss: float
    take_profit: float
    margin_locked: Decimal
    tick: PriceTick


@dataclass(frozen=True)
class OrderResult:
    broker_order_id: str
    fill_price: float
    position: TradePosition


class BrokerAdapter(ABC):
    """Unified execution gateway interface for OANDA, MT5, cTrader, IG, or Paper trading."""

    @abstractmethod
    def place_order(self, request: OrderRequest) -> OrderResult:
        raise NotImplementedError

    @abstractmethod
    def modify_stop_loss(self, broker_order_id: str, new_stop_loss: float, is_breakeven: bool = False) -> None:
        raise NotImplementedError

    @abstractmethod
    def close_position(self, broker_order_id: str, tick: PriceTick, reason: str) -> TradePosition:
        raise NotImplementedError

    @abstractmethod
    def list_open_positions(self, magic_number: int) -> list[TradePosition]:
        """Return ONLY open positions belonging to this bot's magic_number."""
        raise NotImplementedError

    @abstractmethod
    def compute_floating_pnl(self, position: TradePosition, tick: PriceTick) -> Decimal:
        raise NotImplementedError

    @abstractmethod
    def health_check(self) -> bool:
        raise NotImplementedError
