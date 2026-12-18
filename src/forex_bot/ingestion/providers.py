from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from forex_bot.shared.models import Candle, EconomicEvent, PriceTick, SentimentSnapshot


class MarketDataProvider(ABC):
    """Interface for live price ticks and OHLC candles (OANDA, MT5, cTrader, Twelve Data, Polygon)."""

    @abstractmethod
    def get_latest_ticks(self, symbols: list[str]) -> dict[str, PriceTick]:
        raise NotImplementedError

    @abstractmethod
    def get_candles(self, symbol: str, timeframe: str, count: int = 100) -> list[Candle]:
        raise NotImplementedError


class EconomicCalendarProvider(ABC):
    """Interface for high-impact macro events (Trading Economics, Finnhub, Alpha Vantage)."""

    @abstractmethod
    def get_upcoming_events(self, from_utc: datetime, to_utc: datetime) -> list[EconomicEvent]:
        raise NotImplementedError


class RetailSentimentProvider(ABC):
    """Interface for retail positioning & news polarity (OANDA Position Book, IG, Myfxbook + FinBERT)."""

    @abstractmethod
    def get_sentiment(self, symbol: str) -> SentimentSnapshot | None:
        raise NotImplementedError
