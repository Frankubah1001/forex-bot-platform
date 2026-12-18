from forex_bot.ingestion.live_feeds import (
    AlphaVantageNewsClient,
    DEFAULT_FOREX_RSS_FEEDS,
    FinnhubClient,
    ForexFactoryCalendarClient,
    ForexRssFeedClient,
    RssFeedSpec,
    SpotFxRatesClient,
)
from forex_bot.ingestion.live_hub import LiveDataHub
from forex_bot.ingestion.sentiment_scorer import NewsHeadline, aggregate_pair_news_polarity

__all__ = [
    "AlphaVantageNewsClient",
    "DEFAULT_FOREX_RSS_FEEDS",
    "FinnhubClient",
    "ForexFactoryCalendarClient",
    "ForexRssFeedClient",
    "LiveDataHub",
    "NewsHeadline",
    "RssFeedSpec",
    "SpotFxRatesClient",
    "aggregate_pair_news_polarity",
]
