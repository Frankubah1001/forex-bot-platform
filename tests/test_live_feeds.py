from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from forex_bot.analysis.sentiment import SentimentAnalyzer
from forex_bot.core.prompt_parser import DEFAULT_SUPPORTED_PAIRS
from forex_bot.ingestion.live_feeds import (
    AlphaVantageNewsClient,
    DEFAULT_FOREX_RSS_FEEDS,
    FinnhubClient,
    ForexFactoryCalendarClient,
    RssFeedSpec,
    parse_rss_or_atom,
)
from forex_bot.ingestion.live_hub import LiveDataHub
from forex_bot.ingestion.sentiment_scorer import (
    aggregate_pair_news_polarity,
    compute_pair_polarities,
    extract_pairs_and_currencies,
    score_headline_polarity,
)
from forex_bot.execution.oanda_adapter import OandaBrokerAdapter, OandaExchangeRatesClient
from forex_bot.shared.models import BotState, DecisionType, EventImpact, SentimentSnapshot
from forex_bot.web.server import MultiUserTradingRuntime
from test_oanda_live_adapter import make_mock_oanda_exchange_rates_http


SAMPLE_RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>FXStreet Forex News</title>
    <item>
      <title>EUR/USD plunges on recession crisis and dovish ECB shock</title>
      <link>https://www.fxstreet.com/news/eur-usd-plunges</link>
      <description>&lt;p&gt;Euro tumbles after weak Eurozone inflation misses estimates.&lt;/p&gt;</description>
      <pubDate>Fri, 18 Dec 2026 14:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Hawkish Bank of England rate hike sparks Sterling rally</title>
      <link>https://www.fxstreet.com/news/boe-rally</link>
      <description>GBP outperforms major peers as BoE stays resilient.</description>
      <pubDate>Fri, 18 Dec 2026 14:15:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_ALPHAVANTAGE_JSON = json.dumps(
    {
        "feed": [
            {
                "title": "USD surges after hot US inflation report",
                "url": "https://example.com/av-usd-surge",
                "time_published": "20261218T141000",
                "summary": "Federal Reserve tightening bets push the US dollar higher.",
                "source": "Reuters",
                "overall_sentiment_score": 0.48,
                "ticker_sentiment": [
                    {"ticker": "FOREX:USD", "ticker_sentiment_score": "0.62"},
                    {"ticker": "FOREX:EUR", "ticker_sentiment_score": "-0.40"},
                ],
            }
        ]
    }
).encode("utf-8")

SAMPLE_FINNHUB_NEWS_JSON = json.dumps(
    [
        {
            "headline": "USD/JPY tumbles as Bank of Japan signals hawkish tightening",
            "summary": "Yen rallies strongly against the dollar.",
            "url": "https://example.com/fh-usdjpy",
            "source": "Finnhub Wire",
            "datetime": int(datetime(2026, 12, 18, 14, 12, tzinfo=timezone.utc).timestamp()),
        }
    ]
).encode("utf-8")

SAMPLE_FINNHUB_CAL_JSON = json.dumps(
    {
        "economicCalendar": [
            {
                "country": "GB",
                "event": "UK CPI YoY",
                "impact": "high",
                "time": "2026-12-18T16:00:00Z",
            }
        ]
    }
).encode("utf-8")

SAMPLE_SPOT_FX_JSON = json.dumps(
    {
        "result": "success",
        "base_code": "USD",
        "rates": {
            "USD": 1.0,
            "EUR": 0.9200,
            "GBP": 0.7900,
            "JPY": 152.50,
            "AUD": 1.5200,
            "CHF": 0.8850,
            "CAD": 1.3700,
            "NZD": 1.6600,
        },
    }
).encode("utf-8")


class TestLiveForexFeeds(unittest.TestCase):
    def test_all_requested_rss_feeds_configured_with_attribution(self) -> None:
        ids = {f.feed_id for f in DEFAULT_FOREX_RSS_FEEDS}
        self.assertTrue(
            {"fxstreet", "investing_forex", "dailyfx", "actionforex", "ing_think_fx", "myfxbook", "marketpulse"}.issubset(
                ids
            )
        )
        actionforex = next(f for f in DEFAULT_FOREX_RSS_FEEDS if f.feed_id == "actionforex")
        self.assertIn("non-commercial", actionforex.attribution.lower())

    def test_rss_parsing_lexicon_scoring_and_quote_currency_inversion(self) -> None:
        spec = DEFAULT_FOREX_RSS_FEEDS[0]
        headlines = parse_rss_or_atom(SAMPLE_RSS_XML, spec, DEFAULT_SUPPORTED_PAIRS)
        self.assertEqual(len(headlines), 2)
        self.assertLess(headlines[0].pair_polarities["EUR/USD"], -0.65)
        self.assertGreater(headlines[1].pair_polarities["GBP/USD"], 0.3)

        # Hawkish Fed (USD bullish) must invert to bearish for EUR/USD (USD is quote)
        ccys, pairs = extract_pairs_and_currencies(
            "Hawkish Federal Reserve rate hike drives strong US Dollar rally",
            ("EUR/USD", "USD/JPY"),
        )
        self.assertIn("USD", ccys)
        pol = score_headline_polarity("Hawkish Federal Reserve rate hike drives strong US Dollar rally")
        self.assertGreater(pol, 0.5)
        pair_pols = compute_pair_polarities(
            "Hawkish Federal Reserve rate hike drives strong US Dollar rally",
            "",
            ccys,
            pairs,
            pol,
        )
        self.assertLess(pair_pols["EUR/USD"], -0.5)
        self.assertGreater(pair_pols["USD/JPY"], 0.5)

    def test_json_apis_and_forex_factory_calendar_parsers(self) -> None:
        av_items = AlphaVantageNewsClient.parse_response(
            json.loads(SAMPLE_ALPHAVANTAGE_JSON.decode("utf-8")), DEFAULT_SUPPORTED_PAIRS
        )
        self.assertEqual(len(av_items), 1)
        self.assertEqual(av_items[0].provider_type, "ALPHA_VANTAGE")
        # EUR negative (-0.40), USD positive (+0.62) -> EUR/USD bearish
        self.assertLess(av_items[0].pair_polarities["EUR/USD"], -0.4)

        fh_items = FinnhubClient.parse_news_response(
            json.loads(SAMPLE_FINNHUB_NEWS_JSON.decode("utf-8")), DEFAULT_SUPPORTED_PAIRS
        )
        self.assertEqual(len(fh_items), 1)
        self.assertLess(fh_items[0].pair_polarities["USD/JPY"], 0.0)

        fh_cal = FinnhubClient.parse_calendar_response(json.loads(SAMPLE_FINNHUB_CAL_JSON.decode("utf-8")))
        self.assertEqual(len(fh_cal), 1)
        self.assertEqual(fh_cal[0].currency, "GBP")
        self.assertEqual(fh_cal[0].impact, EventImpact.HIGH)

        ff_json = [
            {
                "title": "Non-Farm Employment Change",
                "country": "USD",
                "date": "2026-12-18T14:30:00Z",
                "impact": "High",
            },
            {
                "title": "Bank Holiday",
                "country": "JPY",
                "date": "2026-12-18T00:00:00Z",
                "impact": "Holiday",
            },
        ]
        ff_events = ForexFactoryCalendarClient.parse_json(ff_json)
        self.assertEqual(len(ff_events), 1)
        self.assertEqual(ff_events[0].currency, "USD")
        self.assertEqual(ff_events[0].impact, EventImpact.HIGH)

    def test_live_hub_caching_ttls_and_sqlite_persistence(self) -> None:
        now = datetime(2026, 12, 18, 14, 20, tzinfo=timezone.utc)
        call_counts: dict[str, int] = {}

        ff_calendar_bytes = json.dumps(
            [
                {
                    "title": "US CPI m/m",
                    "country": "USD",
                    "date": (now + timedelta(minutes=15)).isoformat(),
                    "impact": "High",
                }
            ]
        ).encode("utf-8")

        def mock_fetch(url: str, timeout: int = 8) -> bytes:
            call_counts[url] = call_counts.get(url, 0) + 1
            if "faireconomy" in url:
                return ff_calendar_bytes
            if "alphavantage" in url:
                return SAMPLE_ALPHAVANTAGE_JSON
            if "finnhub.io/api/v1/news" in url:
                return SAMPLE_FINNHUB_NEWS_JSON
            if "finnhub.io/api/v1/calendar" in url:
                return SAMPLE_FINNHUB_CAL_JSON
            if "open.er-api.com" in url:
                return SAMPLE_SPOT_FX_JSON
            return SAMPLE_RSS_XML

        rss_pair = (
            RssFeedSpec("fxstreet", "FXStreet", "https://mock.fxstreet/rss"),
            RssFeedSpec("actionforex", "ActionForex", "https://mock.actionforex/feed", attribution="ActionForex"),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "cache.db"
            conn1 = sqlite3.connect(str(db_path), check_same_thread=False)
            conn1.row_factory = sqlite3.Row

            hub = LiveDataHub(
                conn=conn1,
                rss_feeds=rss_pair,
                rss_ttl_seconds=180,
                calendar_ttl_seconds=14400,
                alphavantage_api_key="demo-av-key",
                finnhub_api_key="demo-fh-key",
                fetch_fn=mock_fetch,
            )

            # First poll fetches everything
            r1 = hub.poll_due_feeds(now_utc=now)
            self.assertIn("fxstreet", r1["polled"])
            self.assertIn("forex_factory_calendar", r1["polled"])
            self.assertIn("alphavantage_news", r1["polled"])
            self.assertIn("finnhub_forex", r1["polled"])
            self.assertIn("spot_fx_rates", r1["polled"])
            first_total_calls = sum(call_counts.values())

            # 60 seconds later -> NOTHING polled (all cached!)
            r2 = hub.poll_due_feeds(now_utc=now + timedelta(seconds=60))
            self.assertEqual(r2["polled"], [])
            self.assertEqual(sum(call_counts.values()), first_total_calls)

            # 200 seconds later -> ONLY RSS feeds re-poll; Calendar (4h TTL) & AlphaVantage (15m TTL) stay cached!
            r3 = hub.poll_due_feeds(now_utc=now + timedelta(seconds=200))
            self.assertIn("fxstreet", r3["polled"])
            self.assertIn("actionforex", r3["polled"])
            self.assertIn("forex_factory_calendar", r3["skipped_cached"])
            self.assertIn("alphavantage_news", r3["skipped_cached"])

            # Verify spot FX calculation
            rates = hub.get_spot_rates()
            self.assertAlmostEqual(rates["EUR/USD"], round(1.0 / 0.92, 6), places=4)
            self.assertAlmostEqual(rates["USD/JPY"], 152.50, places=2)
            conn1.close()

            # Restart with fresh LiveDataHub pointing at same SQLite file -> cache restored without re-fetching!
            conn2 = sqlite3.connect(str(db_path), check_same_thread=False)
            conn2.row_factory = sqlite3.Row
            hub2 = LiveDataHub(
                conn=conn2,
                rss_feeds=rss_pair,
                rss_ttl_seconds=180,
                calendar_ttl_seconds=14400,
                alphavantage_api_key="demo-av-key",
                finnhub_api_key="demo-fh-key",
                fetch_fn=mock_fetch,
            )
            before_restart_calls = sum(call_counts.values())
            r4 = hub2.poll_due_feeds(now_utc=now + timedelta(seconds=210))
            self.assertEqual(r4["polled"], [])
            self.assertEqual(sum(call_counts.values()), before_restart_calls)
            self.assertGreaterEqual(len(hub2.get_recent_headlines()), 2)
            self.assertGreaterEqual(
                len(hub2.get_upcoming_events(now - timedelta(hours=1), now + timedelta(days=1))), 1
            )
            conn2.close()

    def test_calendar_triggers_safety_blackout_and_rss_acts_as_secondary_filter(self) -> None:
        now = datetime.now(timezone.utc)
        ff_calendar_bytes = json.dumps(
            [
                {
                    "title": "US Non-Farm Employment Change (Live)",
                    "country": "USD",
                    "date": (now + timedelta(minutes=10)).isoformat(),
                    "impact": "High",
                }
            ]
        ).encode("utf-8")

        def mock_fetch(url: str, timeout: int = 8) -> bytes:
            if "faireconomy" in url:
                return ff_calendar_bytes
            if "open.er-api.com" in url:
                return SAMPLE_SPOT_FX_JSON
            return SAMPLE_RSS_XML

        hub = LiveDataHub(
            rss_feeds=(RssFeedSpec("fxstreet", "FXStreet", "https://mock.fxstreet/rss"),),
            fetch_fn=mock_fetch,
        )
        hub.poll_due_feeds(now_utc=now, force=True)

        # 1) Secondary filter rule: neutral retail + bullish GBP/USD headline must NOT trigger standalone BUY
        neutral_snap = hub.get_sentiment("GBP/USD")
        self.assertIsNotNone(neutral_snap)
        verdict_neutral = SentimentAnalyzer().evaluate(neutral_snap)
        self.assertIsNone(verdict_neutral.bias)

        # 2) Breaking-news shock rule: bearish EUR/USD RSS shock overrides bullish retail sentiment
        eur_pol, cnt = aggregate_pair_news_polarity(hub.get_recent_headlines(), "EUR/USD", now_utc=now)
        self.assertGreater(cnt, 0)
        self.assertLess(eur_pol, -0.65)
        shock_verdict = SentimentAnalyzer().evaluate(
            SentimentSnapshot("EUR/USD", long_pct=75.0, short_pct=25.0, news_polarity=eur_pol)
        )
        self.assertTrue(shock_verdict.news_shock_blocked)
        self.assertIsNone(shock_verdict.bias)

        # 3) Live calendar blackout rule in MultiUserTradingRuntime (using mocked OANDA Exchange Rates API)
        v20_unauth = OandaBrokerAdapter(
            api_token="mock-key",
            http_fn=lambda m, u, h, b, t: (401, b'{"errorMessage":"v20 unauth"}'),
        )
        rates_client = OandaExchangeRatesClient(
            api_key="mock-key",
            http_fn=make_mock_oanda_exchange_rates_http(),
        )
        rt = MultiUserTradingRuntime(
            db_path=":memory:",
            live_data_hub=hub,
            oanda_broker=v20_unauth,
            oanda_rates_client=rates_client,
        )
        rt.sync_live_market_data(force=True)
        try:
            user, _ = rt.register_user("live@example.com", "Live Trader", "StrongPass99!", True)
            rt.submit_kyc(user, "PASSPORT", "P11223344", "United Kingdom", "1991-03-15", "10 Downing St, London")
            rt.deposit_wallet(user, Decimal("1000.00"), "CARD")
            res = rt.prompt_bot(user, "Trade $500 from my wallet on EUR/USD")
            # Because live Forex Factory calendar has HIGH-impact USD NFP in 10 mins, bot auto-pauses for safety!
            self.assertEqual(res["state"], BotState.PAUSED_NEWS.value)
            snap = rt.get_snapshot(user)
            self.assertEqual(len(snap["open_positions"]), 0)
            self.assertTrue(any(a["decision"] == DecisionType.BLOCKED_NEWS.value for a in snap["audit_logs"]))
        finally:
            rt.close()


if __name__ == "__main__":
    unittest.main()
