from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import re
from typing import Any, Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from forex_bot.ingestion.sentiment_scorer import (
    NewsHeadline,
    compute_pair_polarities,
    extract_pairs_and_currencies,
    score_headline_polarity,
)
from forex_bot.shared.models import EconomicEvent, EventImpact

DEFAULT_USER_AGENT = "ForexBotPlatform/1.0 (+https://github.com/Frankubah1001/forex-bot-platform)"


@dataclass(frozen=True)
class RssFeedSpec:
    feed_id: str
    name: str
    url: str
    fallback_urls: tuple[str, ...] = ()
    attribution: str = ""
    description: str = ""


# All 6+ requested free real-time Forex RSS feeds (no API keys required)
DEFAULT_FOREX_RSS_FEEDS: tuple[RssFeedSpec, ...] = (
    RssFeedSpec(
        feed_id="fxstreet",
        name="FXStreet",
        url="https://www.fxstreet.com/rss/news",
        fallback_urls=("https://www.fxstreet.com/rss/analysis",),
        attribution="FXStreet",
        description="Institutional-style coverage of major/minor pairs, central banks, and macro releases.",
    ),
    RssFeedSpec(
        feed_id="investing_forex",
        name="Investing.com Forex",
        url="https://www.investing.com/rss/news_1.rss",
        attribution="Investing.com",
        description="High-frequency updates across currencies, commodities, and global indices.",
    ),
    RssFeedSpec(
        feed_id="dailyfx",
        name="DailyFX (IG)",
        url="https://www.dailyfx.com/feeds/market-news",
        fallback_urls=("https://www.dailyfx.com/feeds/all",),
        attribution="DailyFX / IG",
        description="Real-time market commentary and currency-specific news.",
    ),
    RssFeedSpec(
        feed_id="actionforex",
        name="ActionForex",
        url="https://www.actionforex.com/feed/",
        fallback_urls=("https://www.actionforex.com/category/live-comments/feed/",),
        attribution="ActionForex (actionforex.com — non-commercial attribution required)",
        description="Live FX comments and market overviews.",
    ),
    RssFeedSpec(
        feed_id="ing_think_fx",
        name="ING Think (FX)",
        url="https://think.ing.com/rss/fx",
        fallback_urls=("https://think.ing.com/rss",),
        attribution="ING Think",
        description="Institutional macroeconomic and FX research notes.",
    ),
    RssFeedSpec(
        feed_id="myfxbook",
        name="Myfxbook News",
        url="https://www.myfxbook.com/rss/latest-forex-news",
        attribution="Myfxbook",
        description="Fast-moving retail Forex news summaries.",
    ),
    RssFeedSpec(
        feed_id="marketpulse",
        name="MarketPulse",
        url="https://www.marketpulse.com/feed/",
        attribution="OANDA MarketPulse",
        description="Fundamental research and breaking FX commentary.",
    ),
)

FOREX_FACTORY_CALENDAR_JSON_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FOREX_FACTORY_CALENDAR_XML_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.xml"
OPEN_ER_API_URL = "https://open.er-api.com/v6/latest/USD"

HttpFetchFn = Callable[[str, int], bytes]


def default_http_fetch(url: str, timeout: int = 8) -> bytes:
    req = Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/rss+xml, application/xml, application/json, text/xml, */*",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _clean_html(raw: str | None) -> str:
    if not raw:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


def _parse_datetime(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    text = raw.strip()
    # Try RFC 2822 (RSS pubDate)
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    # Try ISO 8601 (Atom / JSON APIs)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    # Alpha Vantage compact format: YYYYMMDDTHHMMSS
    m = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?", text)
    if m:
        y, mo, d, h, mi, s = (
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6) or "0"),
        )
        return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _article_hash(source_id: str, title: str, url: str) -> str:
    key = f"{source_id}:{url or title}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:16]


def parse_rss_or_atom(
    xml_bytes: bytes,
    spec: RssFeedSpec,
    tracked_pairs: tuple[str, ...],
    max_items: int = 20,
) -> list[NewsHeadline]:
    """Parses RSS 2.0 or Atom XML bytes into scored NewsHeadline objects."""
    root = ET.fromstring(xml_bytes)
    headlines: list[NewsHeadline] = []

    def _local_tag(tag: str) -> str:
        return tag.split("}", 1)[-1].lower()

    items: list[ET.Element] = []
    for elem in root.iter():
        if _local_tag(elem.tag) in {"item", "entry"}:
            items.append(elem)

    for item in items[:max_items]:
        title = ""
        summary = ""
        link = ""
        pub_raw = ""

        for child in item:
            tag = _local_tag(child.tag)
            if tag == "title" and not title:
                title = _clean_html(child.text)
            elif tag in {"description", "summary", "content"} and not summary:
                summary = _clean_html(child.text)
            elif tag == "link" and not link:
                href = child.attrib.get("href")
                link = (href or child.text or "").strip()
            elif tag in {"pubdate", "published", "updated", "date"} and not pub_raw:
                pub_raw = (child.text or "").strip()

        if not title:
            continue

        combined = f"{title}. {summary}"
        currencies, pairs = extract_pairs_and_currencies(combined, tracked_pairs)
        base_pol = score_headline_polarity(title, summary)
        pair_pols = compute_pair_polarities(title, summary, currencies, pairs, base_pol)

        headlines.append(
            NewsHeadline(
                article_id=_article_hash(spec.feed_id, title, link),
                source_id=spec.feed_id,
                source_name=spec.name,
                title=title,
                summary=summary[:300],
                url=link,
                published_at=_parse_datetime(pub_raw),
                currencies=currencies,
                pairs=pairs,
                polarity=base_pol,
                pair_polarities=pair_pols,
                provider_type="RSS",
                attribution=spec.attribution or spec.name,
            )
        )
    return headlines


class ForexRssFeedClient:
    """Fetches and parses a single Forex RSS/Atom feed with fallback URLs."""

    def __init__(self, spec: RssFeedSpec, fetch_fn: HttpFetchFn = default_http_fetch, timeout: int = 8) -> None:
        self.spec = spec
        self.fetch_fn = fetch_fn
        self.timeout = timeout

    def fetch(self, tracked_pairs: tuple[str, ...], max_items: int = 20) -> list[NewsHeadline]:
        urls = (self.spec.url, *self.spec.fallback_urls)
        last_err: Exception | None = None
        for url in urls:
            try:
                raw = self.fetch_fn(url, self.timeout)
                return parse_rss_or_atom(raw, self.spec, tracked_pairs, max_items=max_items)
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"Failed fetching RSS '{self.spec.name}': {last_err}")


class AlphaVantageNewsClient:
    """Alpha Vantage NEWS_SENTIMENT JSON API client with pre-scored currency sentiment tags."""

    BASE_URL = "https://www.alphavantage.co/query"

    def __init__(self, api_key: str, fetch_fn: HttpFetchFn = default_http_fetch, timeout: int = 10) -> None:
        self.api_key = api_key.strip()
        self.fetch_fn = fetch_fn
        self.timeout = timeout

    def fetch(self, tracked_pairs: tuple[str, ...], limit: int = 25) -> list[NewsHeadline]:
        if not self.api_key:
            return []
        params = urlencode(
            {
                "function": "NEWS_SENTIMENT",
                "tickers": "FOREX:EUR,FOREX:USD,FOREX:GBP,FOREX:JPY,FOREX:AUD,FOREX:CHF,FOREX:CAD,FOREX:NZD",
                "limit": str(limit),
                "sort": "LATEST",
                "apikey": self.api_key,
            }
        )
        raw = self.fetch_fn(f"{self.BASE_URL}?{params}", self.timeout)
        payload = json.loads(raw.decode("utf-8"))
        if "Note" in payload or "Information" in payload:
            msg = payload.get("Note") or payload.get("Information")
            raise RuntimeError(f"Alpha Vantage rate limit/notice: {msg}")

        return self.parse_response(payload, tracked_pairs)

    @staticmethod
    def parse_response(payload: dict[str, Any], tracked_pairs: tuple[str, ...]) -> list[NewsHeadline]:
        feed = payload.get("feed") or []
        headlines: list[NewsHeadline] = []
        for item in feed:
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            summary = str(item.get("summary") or "").strip()
            url = str(item.get("url") or "").strip()
            pub_dt = _parse_datetime(item.get("time_published"))
            overall_score = float(item.get("overall_sentiment_score") or 0.0)
            overall_score = round(max(-1.0, min(1.0, overall_score)), 3)

            # Extract per-currency pre-scored sentiment from ticker_sentiment[]
            ccy_scores: dict[str, float] = {}
            for ts in item.get("ticker_sentiment") or []:
                ticker = str(ts.get("ticker") or "").upper()
                if ticker.startswith("FOREX:"):
                    ccy = ticker.split(":", 1)[1]
                    try:
                        ccy_scores[ccy] = float(ts.get("ticker_sentiment_score") or overall_score)
                    except (TypeError, ValueError):
                        pass

            currencies, pairs = extract_pairs_and_currencies(f"{title}. {summary}", tracked_pairs)
            merged_ccys = tuple(sorted(set(currencies) | set(ccy_scores.keys())))
            if not pairs and merged_ccys:
                # Re-map tracked pairs from merged currencies
                _, pairs = extract_pairs_and_currencies(" ".join(merged_ccys), tracked_pairs)

            pair_pols: dict[str, float] = {}
            for pair in pairs:
                base, quote = pair.split("/")
                if base in ccy_scores and quote in ccy_scores:
                    pair_pols[pair] = round(max(-1.0, min(1.0, (ccy_scores[base] - ccy_scores[quote]) / 2.0)), 3)
                elif base in ccy_scores:
                    pair_pols[pair] = round(max(-1.0, min(1.0, ccy_scores[base])), 3)
                elif quote in ccy_scores:
                    pair_pols[pair] = round(max(-1.0, min(1.0, -ccy_scores[quote])), 3)
                else:
                    pair_pols[pair] = overall_score

            headlines.append(
                NewsHeadline(
                    article_id=_article_hash("alphavantage", title, url),
                    source_id="alphavantage",
                    source_name=f"Alpha Vantage ({item.get('source', 'News')})",
                    title=title,
                    summary=summary[:300],
                    url=url,
                    published_at=pub_dt,
                    currencies=merged_ccys,
                    pairs=pairs,
                    polarity=overall_score,
                    pair_polarities=pair_pols,
                    provider_type="ALPHA_VANTAGE",
                    attribution="Alpha Vantage News & Sentiment API",
                )
            )
        return headlines


class FinnhubClient:
    """Finnhub REST API client for Forex News and Economic Calendar releases."""

    BASE_URL = "https://finnhub.io/api/v1"

    def __init__(self, api_key: str, fetch_fn: HttpFetchFn = default_http_fetch, timeout: int = 10) -> None:
        self.api_key = api_key.strip()
        self.fetch_fn = fetch_fn
        self.timeout = timeout

    def fetch_forex_news(self, tracked_pairs: tuple[str, ...], limit: int = 25) -> list[NewsHeadline]:
        if not self.api_key:
            return []
        url = f"{self.BASE_URL}/news?category=forex&token={self.api_key}"
        raw = self.fetch_fn(url, self.timeout)
        items = json.loads(raw.decode("utf-8"))
        if isinstance(items, dict) and "error" in items:
            raise RuntimeError(f"Finnhub news error: {items['error']}")
        return self.parse_news_response(items, tracked_pairs, limit=limit)

    @staticmethod
    def parse_news_response(
        items: list[dict[str, Any]],
        tracked_pairs: tuple[str, ...],
        limit: int = 25,
    ) -> list[NewsHeadline]:
        headlines: list[NewsHeadline] = []
        for item in items[:limit]:
            title = str(item.get("headline") or "").strip()
            if not title:
                continue
            summary = _clean_html(item.get("summary"))
            url = str(item.get("url") or "").strip()
            ts = item.get("datetime")
            pub_dt = (
                datetime.fromtimestamp(int(ts), tz=timezone.utc)
                if isinstance(ts, (int, float))
                else datetime.now(timezone.utc)
            )
            currencies, pairs = extract_pairs_and_currencies(f"{title}. {summary}", tracked_pairs)
            base_pol = score_headline_polarity(title, summary)
            pair_pols = compute_pair_polarities(title, summary, currencies, pairs, base_pol)
            headlines.append(
                NewsHeadline(
                    article_id=_article_hash("finnhub", title, url),
                    source_id="finnhub",
                    source_name=f"Finnhub ({item.get('source', 'Forex')})",
                    title=title,
                    summary=summary[:300],
                    url=url,
                    published_at=pub_dt,
                    currencies=currencies,
                    pairs=pairs,
                    polarity=base_pol,
                    pair_polarities=pair_pols,
                    provider_type="FINNHUB",
                    attribution="Finnhub Forex News API",
                )
            )
        return headlines

    def fetch_economic_calendar(self, from_utc: datetime, to_utc: datetime) -> list[EconomicEvent]:
        if not self.api_key:
            return []
        params = urlencode(
            {
                "from": from_utc.strftime("%Y-%m-%d"),
                "to": to_utc.strftime("%Y-%m-%d"),
                "token": self.api_key,
            }
        )
        raw = self.fetch_fn(f"{self.BASE_URL}/calendar/economic?{params}", self.timeout)
        payload = json.loads(raw.decode("utf-8"))
        if isinstance(payload, dict) and "error" in payload:
            raise RuntimeError(f"Finnhub calendar error: {payload['error']}")
        return self.parse_calendar_response(payload)

    @staticmethod
    def parse_calendar_response(payload: dict[str, Any]) -> list[EconomicEvent]:
        country_to_ccy = {
            "US": "USD", "EU": "EUR", "DE": "EUR", "FR": "EUR", "GB": "GBP", "UK": "GBP",
            "JP": "JPY", "CH": "CHF", "AU": "AUD", "CA": "CAD", "NZ": "NZD",
        }
        impact_map = {"high": EventImpact.HIGH, "medium": EventImpact.MEDIUM, "low": EventImpact.LOW}
        events: list[EconomicEvent] = []
        for row in payload.get("economicCalendar") or []:
            country = str(row.get("country") or "").upper()
            ccy = country_to_ccy.get(country, country[:3])
            if len(ccy) != 3:
                continue
            title = str(row.get("event") or "").strip()
            if not title:
                continue
            impact = impact_map.get(str(row.get("impact") or "low").lower(), EventImpact.LOW)
            sched = _parse_datetime(str(row.get("time") or ""))
            ev_id = hashlib.sha256(f"finnhub:{ccy}:{title}:{sched.isoformat()}".encode()).hexdigest()[:16]
            events.append(
                EconomicEvent(
                    event_id=f"fh-{ev_id}",
                    currency=ccy,
                    title=title,
                    impact=impact,
                    scheduled_at_utc=sched,
                )
            )
        return events


class ForexFactoryCalendarClient:
    """Polls the free weekly Forex Factory JSON/XML economic calendar (cached for hours, never per tick)."""

    def __init__(self, fetch_fn: HttpFetchFn = default_http_fetch, timeout: int = 10) -> None:
        self.fetch_fn = fetch_fn
        self.timeout = timeout

    def fetch(self) -> list[EconomicEvent]:
        try:
            raw = self.fetch_fn(FOREX_FACTORY_CALENDAR_JSON_URL, self.timeout)
            return self.parse_json(json.loads(raw.decode("utf-8")))
        except Exception:
            raw_xml = self.fetch_fn(FOREX_FACTORY_CALENDAR_XML_URL, self.timeout)
            return self.parse_xml(raw_xml)

    @staticmethod
    def parse_json(rows: list[dict[str, Any]]) -> list[EconomicEvent]:
        impact_map = {"high": EventImpact.HIGH, "medium": EventImpact.MEDIUM, "low": EventImpact.LOW}
        events: list[EconomicEvent] = []
        for row in rows:
            ccy = str(row.get("country") or "").strip().upper()
            title = str(row.get("title") or "").strip()
            if len(ccy) != 3 or not title:
                continue
            impact_str = str(row.get("impact") or "low").strip().lower()
            if impact_str == "holiday":
                continue
            impact = impact_map.get(impact_str, EventImpact.LOW)
            sched = _parse_datetime(str(row.get("date") or ""))
            ev_id = hashlib.sha256(f"ff:{ccy}:{title}:{sched.isoformat()}".encode()).hexdigest()[:16]
            events.append(
                EconomicEvent(
                    event_id=f"ff-{ev_id}",
                    currency=ccy,
                    title=title,
                    impact=impact,
                    scheduled_at_utc=sched,
                )
            )
        return events

    @staticmethod
    def parse_xml(xml_bytes: bytes) -> list[EconomicEvent]:
        impact_map = {"high": EventImpact.HIGH, "medium": EventImpact.MEDIUM, "low": EventImpact.LOW}
        root = ET.fromstring(xml_bytes)
        events: list[EconomicEvent] = []
        for ev in root.findall(".//event"):
            ccy = (ev.findtext("country") or "").strip().upper()
            title = (ev.findtext("title") or "").strip()
            impact_str = (ev.findtext("impact") or "low").strip().lower()
            date_s = (ev.findtext("date") or "").strip()
            time_s = (ev.findtext("time") or "00:00am").strip()
            if len(ccy) != 3 or not title or impact_str == "holiday":
                continue
            sched = datetime.now(timezone.utc)
            try:
                # Format: MM-DD-YYYY + hh:mmam
                sched = datetime.strptime(f"{date_s} {time_s.upper()}", "%m-%d-%Y %I:%M%p").replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                pass
            ev_id = hashlib.sha256(f"ff:{ccy}:{title}:{sched.isoformat()}".encode()).hexdigest()[:16]
            events.append(
                EconomicEvent(
                    event_id=f"ff-{ev_id}",
                    currency=ccy,
                    title=title,
                    impact=impact_map.get(impact_str, EventImpact.LOW),
                    scheduled_at_utc=sched,
                )
            )
        return events


class SpotFxRatesClient:
    """Fetches free real-world spot FX reference rates (open.er-api.com, no API key required)."""

    def __init__(self, fetch_fn: HttpFetchFn = default_http_fetch, timeout: int = 8) -> None:
        self.fetch_fn = fetch_fn
        self.timeout = timeout

    def fetch_pair_rates(self, pairs: tuple[str, ...]) -> dict[str, float]:
        raw = self.fetch_fn(OPEN_ER_API_URL, self.timeout)
        payload = json.loads(raw.decode("utf-8"))
        usd_rates: dict[str, float] = payload.get("rates") or {}
        if not usd_rates:
            raise RuntimeError("Spot FX rates response missing 'rates' map.")
        result: dict[str, float] = {}
        for pair in pairs:
            base, quote = pair.split("/")
            r_base = float(usd_rates.get(base, 0.0))
            r_quote = float(usd_rates.get(quote, 0.0))
            if r_base > 0 and r_quote > 0:
                # USD/quote divided by USD/base gives base/quote
                result[pair] = round(r_quote / r_base, 6)
        return result
