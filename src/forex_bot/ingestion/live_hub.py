from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import threading
from typing import Any

from forex_bot.core.prompt_parser import DEFAULT_SUPPORTED_PAIRS
from forex_bot.ingestion.live_feeds import (
    AlphaVantageNewsClient,
    DEFAULT_FOREX_RSS_FEEDS,
    FinnhubClient,
    ForexFactoryCalendarClient,
    ForexRssFeedClient,
    HttpFetchFn,
    RssFeedSpec,
    SpotFxRatesClient,
    default_http_fetch,
)
from forex_bot.ingestion.providers import EconomicCalendarProvider, RetailSentimentProvider
from forex_bot.ingestion.sentiment_scorer import NewsHeadline, aggregate_pair_news_polarity
from forex_bot.shared.models import EconomicEvent, EventImpact, SentimentSnapshot


@dataclass
class FeedSyncRecord:
    feed_id: str
    name: str
    category: str  # RSS | JSON_API | CALENDAR | SPOT_RATES
    ttl_seconds: int
    status: str = "IDLE"  # IDLE | OK | ERROR | DISABLED
    last_fetched_at: datetime | None = None
    items_count: int = 0
    last_error: str = ""
    attribution: str = ""


class LiveDataHub(EconomicCalendarProvider, RetailSentimentProvider):
    """Rate-limit-safe, SQLite-cached aggregator for live Forex RSS feeds, JSON APIs, and Economic Calendar.

    Design guarantees:
    - RSS feeds poll at most once every `rss_ttl_seconds` (default 180s = 3 min, min 120s).
    - Economic calendar polls at most once every `calendar_ttl_seconds` (default 14,400s = 4 hrs, min 3,600s).
    - Alpha Vantage & Finnhub JSON APIs activate automatically when keys are configured and respect TTLs.
    - Calendar events drive safety news-blackout pauses; RSS/API headlines serve only as secondary sentiment
      confirmation & breaking-news shock filters, never as standalone trade triggers.
    """

    MIN_RSS_TTL_SECONDS = 120
    MIN_CALENDAR_TTL_SECONDS = 3600

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        tracked_pairs: tuple[str, ...] = DEFAULT_SUPPORTED_PAIRS,
        rss_feeds: tuple[RssFeedSpec, ...] = DEFAULT_FOREX_RSS_FEEDS,
        rss_ttl_seconds: int = 180,
        calendar_ttl_seconds: int = 14400,
        alphavantage_ttl_seconds: int = 900,
        finnhub_ttl_seconds: int = 300,
        spot_rates_ttl_seconds: int = 300,
        alphavantage_api_key: str | None = None,
        finnhub_api_key: str | None = None,
        live_mode_enabled: bool = True,
        fetch_fn: HttpFetchFn = default_http_fetch,
    ) -> None:
        self.lock = threading.RLock()
        self._conn = conn
        self.tracked_pairs = tracked_pairs
        self.rss_feeds = rss_feeds
        self.rss_ttl_seconds = max(self.MIN_RSS_TTL_SECONDS, int(rss_ttl_seconds))
        self.calendar_ttl_seconds = max(self.MIN_CALENDAR_TTL_SECONDS, int(calendar_ttl_seconds))
        self.alphavantage_ttl_seconds = max(300, int(alphavantage_ttl_seconds))
        self.finnhub_ttl_seconds = max(120, int(finnhub_ttl_seconds))
        self.spot_rates_ttl_seconds = max(60, int(spot_rates_ttl_seconds))

        self.alphavantage_api_key = (
            alphavantage_api_key if alphavantage_api_key is not None else os.environ.get("ALPHAVANTAGE_API_KEY", "")
        ).strip()
        self.finnhub_api_key = (
            finnhub_api_key if finnhub_api_key is not None else os.environ.get("FINNHUB_API_KEY", "")
        ).strip()
        self.live_mode_enabled = live_mode_enabled
        self.fetch_fn = fetch_fn

        self._headlines_by_id: dict[str, NewsHeadline] = {}
        self._events_by_id: dict[str, EconomicEvent] = {}
        self._spot_rates: dict[str, float] = {}
        self._sync_records: dict[str, FeedSyncRecord] = {}
        self._init_sync_records()

        if self._conn is not None:
            self._init_cache_schema()
            self._load_cache_from_db()

    def _init_sync_records(self) -> None:
        for spec in self.rss_feeds:
            self._sync_records[spec.feed_id] = FeedSyncRecord(
                feed_id=spec.feed_id,
                name=spec.name,
                category="RSS",
                ttl_seconds=self.rss_ttl_seconds,
                attribution=spec.attribution,
            )
        self._sync_records["forex_factory_calendar"] = FeedSyncRecord(
            feed_id="forex_factory_calendar",
            name="Forex Factory Calendar",
            category="CALENDAR",
            ttl_seconds=self.calendar_ttl_seconds,
            attribution="Forex Factory (faireconomy.media)",
        )
        self._sync_records["alphavantage_news"] = FeedSyncRecord(
            feed_id="alphavantage_news",
            name="Alpha Vantage News & Sentiment",
            category="JSON_API",
            ttl_seconds=self.alphavantage_ttl_seconds,
            status="IDLE" if self.alphavantage_api_key else "DISABLED",
            attribution="Alpha Vantage API",
        )
        self._sync_records["finnhub_forex"] = FeedSyncRecord(
            feed_id="finnhub_forex",
            name="Finnhub Forex News & Calendar",
            category="JSON_API",
            ttl_seconds=self.finnhub_ttl_seconds,
            status="IDLE" if self.finnhub_api_key else "DISABLED",
            attribution="Finnhub API",
        )
        self._sync_records["spot_fx_rates"] = FeedSyncRecord(
            feed_id="spot_fx_rates",
            name="Live Spot FX Reference Rates",
            category="SPOT_RATES",
            ttl_seconds=self.spot_rates_ttl_seconds,
            attribution="Open ExchangeRate-API",
        )

    def _init_cache_schema(self) -> None:
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS news_articles (
                article_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                source_name TEXT NOT NULL,
                provider_type TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                url TEXT NOT NULL,
                currencies_json TEXT NOT NULL,
                pairs_json TEXT NOT NULL,
                polarity REAL NOT NULL,
                pair_polarities_json TEXT NOT NULL,
                attribution TEXT NOT NULL,
                published_at TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS economic_events_cache (
                event_id TEXT PRIMARY KEY,
                currency TEXT NOT NULL,
                title TEXT NOT NULL,
                impact TEXT NOT NULL,
                scheduled_at_utc TEXT NOT NULL,
                source TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feed_sync_state (
                feed_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                ttl_seconds INTEGER NOT NULL,
                status TEXT NOT NULL,
                last_fetched_at TEXT,
                items_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self._conn.commit()

    def _load_cache_from_db(self) -> None:
        assert self._conn is not None
        cutoff = datetime.now(timezone.utc) - timedelta(hours=36)
        for row in self._conn.execute(
            "SELECT * FROM news_articles ORDER BY published_at DESC LIMIT 200"
        ).fetchall():
            pub_dt = datetime.fromisoformat(row["published_at"])
            if pub_dt < cutoff:
                continue
            h = NewsHeadline(
                article_id=row["article_id"],
                source_id=row["source_id"],
                source_name=row["source_name"],
                provider_type=row["provider_type"],
                title=row["title"],
                summary=row["summary"],
                url=row["url"],
                currencies=tuple(json.loads(row["currencies_json"])),
                pairs=tuple(json.loads(row["pairs_json"])),
                polarity=float(row["polarity"]),
                pair_polarities=json.loads(row["pair_polarities_json"]),
                attribution=row["attribution"],
                published_at=pub_dt,
            )
            self._headlines_by_id[h.article_id] = h

        for row in self._conn.execute("SELECT * FROM economic_events_cache").fetchall():
            ev = EconomicEvent(
                event_id=row["event_id"],
                currency=row["currency"],
                title=row["title"],
                impact=EventImpact(row["impact"]),
                scheduled_at_utc=datetime.fromisoformat(row["scheduled_at_utc"]),
            )
            self._events_by_id[ev.event_id] = ev

        for row in self._conn.execute("SELECT * FROM feed_sync_state").fetchall():
            rec = self._sync_records.get(row["feed_id"])
            if rec is None:
                continue
            rec.last_fetched_at = (
                datetime.fromisoformat(row["last_fetched_at"]) if row["last_fetched_at"] else None
            )
            rec.items_count = int(row["items_count"])
            rec.last_error = row["last_error"]
            if rec.status != "DISABLED":
                rec.status = row["status"]

    def _persist_headlines(self, headlines: list[NewsHeadline], fetched_at: datetime) -> None:
        if self._conn is None or not headlines:
            return
        for h in headlines:
            self._conn.execute(
                """
                INSERT INTO news_articles (
                    article_id, source_id, source_name, provider_type, title, summary, url,
                    currencies_json, pairs_json, polarity, pair_polarities_json,
                    attribution, published_at, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(article_id) DO UPDATE SET
                    polarity=excluded.polarity,
                    pair_polarities_json=excluded.pair_polarities_json,
                    fetched_at=excluded.fetched_at
                """,
                (
                    h.article_id,
                    h.source_id,
                    h.source_name,
                    h.provider_type,
                    h.title,
                    h.summary,
                    h.url,
                    json.dumps(list(h.currencies)),
                    json.dumps(list(h.pairs)),
                    h.polarity,
                    json.dumps(h.pair_polarities),
                    h.attribution,
                    h.published_at.isoformat(),
                    fetched_at.isoformat(),
                ),
            )
        self._conn.commit()

    def _persist_events(self, events: list[EconomicEvent], source: str, fetched_at: datetime) -> None:
        if self._conn is None or not events:
            return
        for ev in events:
            self._conn.execute(
                """
                INSERT INTO economic_events_cache (
                    event_id, currency, title, impact, scheduled_at_utc, source, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    impact=excluded.impact,
                    scheduled_at_utc=excluded.scheduled_at_utc,
                    fetched_at=excluded.fetched_at
                """,
                (
                    ev.event_id,
                    ev.currency,
                    ev.title,
                    ev.impact.value,
                    ev.scheduled_at_utc.isoformat(),
                    source,
                    fetched_at.isoformat(),
                ),
            )
        self._conn.commit()

    def _persist_sync_record(self, rec: FeedSyncRecord) -> None:
        if self._conn is None:
            return
        self._conn.execute(
            """
            INSERT INTO feed_sync_state (
                feed_id, name, category, ttl_seconds, status, last_fetched_at, items_count, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(feed_id) DO UPDATE SET
                ttl_seconds=excluded.ttl_seconds,
                status=excluded.status,
                last_fetched_at=excluded.last_fetched_at,
                items_count=excluded.items_count,
                last_error=excluded.last_error
            """,
            (
                rec.feed_id,
                rec.name,
                rec.category,
                rec.ttl_seconds,
                rec.status,
                rec.last_fetched_at.isoformat() if rec.last_fetched_at else None,
                rec.items_count,
                rec.last_error,
            ),
        )
        self._conn.commit()

    def configure(
        self,
        live_mode_enabled: bool | None = None,
        alphavantage_api_key: str | None = None,
        finnhub_api_key: str | None = None,
        rss_ttl_seconds: int | None = None,
        calendar_ttl_seconds: int | None = None,
    ) -> None:
        with self.lock:
            if live_mode_enabled is not None:
                self.live_mode_enabled = bool(live_mode_enabled)
            if alphavantage_api_key is not None:
                self.alphavantage_api_key = alphavantage_api_key.strip()
                self._sync_records["alphavantage_news"].status = (
                    "IDLE" if self.alphavantage_api_key else "DISABLED"
                )
            if finnhub_api_key is not None:
                self.finnhub_api_key = finnhub_api_key.strip()
                self._sync_records["finnhub_forex"].status = (
                    "IDLE" if self.finnhub_api_key else "DISABLED"
                )
            if rss_ttl_seconds is not None:
                self.rss_ttl_seconds = max(self.MIN_RSS_TTL_SECONDS, int(rss_ttl_seconds))
                for spec in self.rss_feeds:
                    self._sync_records[spec.feed_id].ttl_seconds = self.rss_ttl_seconds
            if calendar_ttl_seconds is not None:
                self.calendar_ttl_seconds = max(self.MIN_CALENDAR_TTL_SECONDS, int(calendar_ttl_seconds))
                self._sync_records["forex_factory_calendar"].ttl_seconds = self.calendar_ttl_seconds

    @staticmethod
    def _is_due(rec: FeedSyncRecord, now: datetime, force: bool) -> bool:
        if force:
            return True
        if rec.last_fetched_at is None:
            return True
        return (now - rec.last_fetched_at).total_seconds() >= rec.ttl_seconds

    def poll_due_feeds(self, now_utc: datetime | None = None, force: bool = False) -> dict[str, Any]:
        """Polls any RSS feeds, JSON APIs, Calendar, and Spot FX rates whose cache TTL has expired."""
        now = now_utc or datetime.now(timezone.utc)
        polled: list[str] = []
        skipped_cached: list[str] = []
        errors: dict[str, str] = {}

        if not self.live_mode_enabled and not force:
            return {"polled": [], "skipped_cached": list(self._sync_records.keys()), "errors": {}}

        # 1. Free Real-Time Forex RSS Feeds
        for spec in self.rss_feeds:
            rec = self._sync_records[spec.feed_id]
            if not self._is_due(rec, now, force):
                skipped_cached.append(spec.feed_id)
                continue
            client = ForexRssFeedClient(spec, fetch_fn=self.fetch_fn)
            try:
                items = client.fetch(self.tracked_pairs)
                with self.lock:
                    for h in items:
                        self._headlines_by_id[h.article_id] = h
                    rec.status = "OK"
                    rec.last_fetched_at = now
                    rec.items_count = len(items)
                    rec.last_error = ""
                    self._persist_headlines(items, now)
                    self._persist_sync_record(rec)
                polled.append(spec.feed_id)
            except Exception as exc:
                with self.lock:
                    rec.status = "ERROR"
                    rec.last_fetched_at = now
                    rec.last_error = str(exc)[:220]
                    self._persist_sync_record(rec)
                errors[spec.feed_id] = rec.last_error

        # 2. Free Economic Calendar (Forex Factory weekly JSON/XML, cached for hours)
        cal_rec = self._sync_records["forex_factory_calendar"]
        if self._is_due(cal_rec, now, force):
            cal_client = ForexFactoryCalendarClient(fetch_fn=self.fetch_fn)
            try:
                events = cal_client.fetch()
                with self.lock:
                    for ev in events:
                        self._events_by_id[ev.event_id] = ev
                    cal_rec.status = "OK"
                    cal_rec.last_fetched_at = now
                    cal_rec.items_count = len(events)
                    cal_rec.last_error = ""
                    self._persist_events(events, "forex_factory", now)
                    self._persist_sync_record(cal_rec)
                polled.append("forex_factory_calendar")
            except Exception as exc:
                with self.lock:
                    cal_rec.status = "ERROR"
                    cal_rec.last_fetched_at = now
                    cal_rec.last_error = str(exc)[:220]
                    self._persist_sync_record(cal_rec)
                errors["forex_factory_calendar"] = cal_rec.last_error
        else:
            skipped_cached.append("forex_factory_calendar")

        # 3. Alpha Vantage News & Sentiment JSON API (when API key configured)
        av_rec = self._sync_records["alphavantage_news"]
        if self.alphavantage_api_key:
            if self._is_due(av_rec, now, force):
                av_client = AlphaVantageNewsClient(self.alphavantage_api_key, fetch_fn=self.fetch_fn)
                try:
                    items = av_client.fetch(self.tracked_pairs)
                    with self.lock:
                        for h in items:
                            self._headlines_by_id[h.article_id] = h
                        av_rec.status = "OK"
                        av_rec.last_fetched_at = now
                        av_rec.items_count = len(items)
                        av_rec.last_error = ""
                        self._persist_headlines(items, now)
                        self._persist_sync_record(av_rec)
                    polled.append("alphavantage_news")
                except Exception as exc:
                    with self.lock:
                        av_rec.status = "ERROR"
                        av_rec.last_fetched_at = now
                        av_rec.last_error = str(exc)[:220]
                        self._persist_sync_record(av_rec)
                    errors["alphavantage_news"] = av_rec.last_error
            else:
                skipped_cached.append("alphavantage_news")

        # 4. Finnhub Forex News & Economic Calendar JSON API (when API key configured)
        fh_rec = self._sync_records["finnhub_forex"]
        if self.finnhub_api_key:
            if self._is_due(fh_rec, now, force):
                fh_client = FinnhubClient(self.finnhub_api_key, fetch_fn=self.fetch_fn)
                try:
                    news_items = fh_client.fetch_forex_news(self.tracked_pairs)
                    cal_items: list[EconomicEvent] = []
                    try:
                        cal_items = fh_client.fetch_economic_calendar(now - timedelta(days=1), now + timedelta(days=7))
                    except Exception:
                        pass  # Free-tier Finnhub accounts may restrict economic calendar while allowing forex news
                    with self.lock:
                        for h in news_items:
                            self._headlines_by_id[h.article_id] = h
                        for ev in cal_items:
                            self._events_by_id[ev.event_id] = ev
                        fh_rec.status = "OK"
                        fh_rec.last_fetched_at = now
                        fh_rec.items_count = len(news_items) + len(cal_items)
                        fh_rec.last_error = ""
                        self._persist_headlines(news_items, now)
                        self._persist_events(cal_items, "finnhub", now)
                        self._persist_sync_record(fh_rec)
                    polled.append("finnhub_forex")
                except Exception as exc:
                    with self.lock:
                        fh_rec.status = "ERROR"
                        fh_rec.last_fetched_at = now
                        fh_rec.last_error = str(exc)[:220]
                        self._persist_sync_record(fh_rec)
                    errors["finnhub_forex"] = fh_rec.last_error
            else:
                skipped_cached.append("finnhub_forex")

        # 5. Live Spot FX Reference Rates (free, cached)
        fx_rec = self._sync_records["spot_fx_rates"]
        if self._is_due(fx_rec, now, force):
            fx_client = SpotFxRatesClient(fetch_fn=self.fetch_fn)
            try:
                rates = fx_client.fetch_pair_rates(self.tracked_pairs)
                with self.lock:
                    self._spot_rates = rates
                    fx_rec.status = "OK"
                    fx_rec.last_fetched_at = now
                    fx_rec.items_count = len(rates)
                    fx_rec.last_error = ""
                    self._persist_sync_record(fx_rec)
                polled.append("spot_fx_rates")
            except Exception as exc:
                with self.lock:
                    fx_rec.status = "ERROR"
                    fx_rec.last_fetched_at = now
                    fx_rec.last_error = str(exc)[:220]
                    self._persist_sync_record(fx_rec)
                errors["spot_fx_rates"] = fx_rec.last_error
        else:
            skipped_cached.append("spot_fx_rates")

        # Prune stale in-memory headlines older than 48h
        with self.lock:
            prune_cutoff = now - timedelta(hours=48)
            stale_ids = [aid for aid, h in self._headlines_by_id.items() if h.published_at < prune_cutoff]
            for aid in stale_ids:
                self._headlines_by_id.pop(aid, None)

        return {"polled": polled, "skipped_cached": skipped_cached, "errors": errors}

    # ------------------------------------------------------------------
    # Provider interfaces for TradingEngine decision making
    # ------------------------------------------------------------------
    def get_upcoming_events(self, from_utc: datetime, to_utc: datetime) -> list[EconomicEvent]:
        with self.lock:
            events = [
                ev
                for ev in self._events_by_id.values()
                if from_utc <= ev.scheduled_at_utc <= to_utc
            ]
            events.sort(key=lambda e: e.scheduled_at_utc)
            return events

    def get_sentiment(self, symbol: str) -> SentimentSnapshot | None:
        with self.lock:
            now = datetime.now(timezone.utc)
            pol, count = aggregate_pair_news_polarity(self._headlines_by_id.values(), symbol, now_utc=now)
            if count == 0:
                return None
            # RSS/API news is used strictly as secondary sentiment confirmation (neutral 50/50 retail baseline here)
            return SentimentSnapshot(
                symbol=symbol,
                long_pct=50.0,
                short_pct=50.0,
                news_polarity=pol,
                source=f"Live RSS/API News ({count} headlines)",
                captured_at=now,
            )

    def enrich_sentiments(
        self,
        base_sentiments: dict[str, SentimentSnapshot],
        now_utc: datetime | None = None,
    ) -> dict[str, SentimentSnapshot]:
        """Injects live aggregated RSS + JSON API news_polarity into each pair's SentimentSnapshot.

        Headlines act ONLY as secondary sentiment confirmation and breaking-news shock protection,
        never replacing primary trend/strength signals as a standalone buy/sell trigger.
        """
        now = now_utc or datetime.now(timezone.utc)
        enriched: dict[str, SentimentSnapshot] = {}
        with self.lock:
            headlines = list(self._headlines_by_id.values())
        for sym, base in base_sentiments.items():
            pol, count = aggregate_pair_news_polarity(headlines, sym, now_utc=now)
            if count > 0 and self.live_mode_enabled:
                enriched[sym] = SentimentSnapshot(
                    symbol=sym,
                    long_pct=base.long_pct,
                    short_pct=base.short_pct,
                    news_polarity=pol,
                    source=f"{base.source} + Live News ({count})",
                    captured_at=now,
                )
            else:
                enriched[sym] = base
        return enriched

    def get_spot_rates(self) -> dict[str, float]:
        with self.lock:
            return dict(self._spot_rates)

    def get_recent_headlines(self, limit: int = 30) -> list[NewsHeadline]:
        with self.lock:
            items = sorted(self._headlines_by_id.values(), key=lambda h: h.published_at, reverse=True)
            return items[:limit]

    def get_status_payload(self, now_utc: datetime | None = None) -> dict[str, Any]:
        now = now_utc or datetime.now(timezone.utc)
        with self.lock:
            sources = []
            for rec in self._sync_records.values():
                next_due_in = 0
                if rec.last_fetched_at is not None:
                    elapsed = (now - rec.last_fetched_at).total_seconds()
                    next_due_in = max(0, int(rec.ttl_seconds - elapsed))
                sources.append(
                    {
                        "feed_id": rec.feed_id,
                        "name": rec.name,
                        "category": rec.category,
                        "status": rec.status,
                        "ttl_seconds": rec.ttl_seconds,
                        "next_refresh_seconds": next_due_in,
                        "last_fetched_at": rec.last_fetched_at.isoformat() if rec.last_fetched_at else None,
                        "items_count": rec.items_count,
                        "last_error": rec.last_error,
                        "attribution": rec.attribution,
                    }
                )

            headlines = [
                {
                    "article_id": h.article_id,
                    "source_id": h.source_id,
                    "source_name": h.source_name,
                    "provider_type": h.provider_type,
                    "title": h.title,
                    "summary": h.summary,
                    "url": h.url,
                    "currencies": list(h.currencies),
                    "pairs": list(h.pairs),
                    "polarity": h.polarity,
                    "pair_polarities": h.pair_polarities,
                    "attribution": h.attribution,
                    "published_at": h.published_at.isoformat(),
                }
                for h in self.get_recent_headlines(25)
            ]

            upcoming_events = [
                {
                    "event_id": ev.event_id,
                    "currency": ev.currency,
                    "title": ev.title,
                    "impact": ev.impact.value,
                    "scheduled_at_utc": ev.scheduled_at_utc.isoformat(),
                }
                for ev in self.get_upcoming_events(now - timedelta(hours=2), now + timedelta(days=5))[:25]
            ]

            pair_polarities: dict[str, dict[str, Any]] = {}
            all_headlines = list(self._headlines_by_id.values())
            for pair in self.tracked_pairs:
                pol, cnt = aggregate_pair_news_polarity(all_headlines, pair, now_utc=now)
                pair_polarities[pair] = {"polarity": pol, "headline_count": cnt}

            return {
                "live_mode_enabled": self.live_mode_enabled,
                "rss_ttl_seconds": self.rss_ttl_seconds,
                "calendar_ttl_seconds": self.calendar_ttl_seconds,
                "alphavantage_configured": bool(self.alphavantage_api_key),
                "finnhub_configured": bool(self.finnhub_api_key),
                "sources": sources,
                "pair_news_sentiment": pair_polarities,
                "spot_rates": dict(self._spot_rates),
                "headlines": headlines,
                "upcoming_events": upcoming_events,
            }
