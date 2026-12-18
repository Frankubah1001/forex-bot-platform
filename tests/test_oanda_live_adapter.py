from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import unittest

from forex_bot.execution.base_broker import OrderRequest
from forex_bot.execution.oanda_adapter import OandaBrokerAdapter, OandaExchangeRatesClient
from forex_bot.shared.config import GoogleAuthConfig, OandaConfig, PaystackConfig, PlatformSettings, SmtpConfig
from forex_bot.shared.models import PriceTick, TradeSide
from forex_bot.web.server import MultiUserTradingRuntime


def make_mock_oanda_exchange_rates_http(start_price_by_pair: dict[str, tuple[float, float]] | None = None):
    specs = start_price_by_pair or {
        "EUR/USD": (1.1000, 0.0007),
        "GBP/USD": (1.2700, 0.0008),
        "USD/JPY": (153.50, -0.07),
        "GBP/JPY": (194.00, 0.01),
        "AUD/USD": (0.6600, 0.0005),
        "USD/CHF": (0.8850, -0.0005),
        "USD/CAD": (1.3650, 0.0001),
        "NZD/USD": (0.6050, 0.0004),
    }

    def mock_http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int):
        if "/rates/candle.json" in url:
            return 200, json.dumps(
                {
                    "meta": {"request_time": "2026-06-18T00:00:00+00:00"},
                    "quotes": [
                        {
                            "open_time": "2026-06-18T00:00:00+00:00",
                            "close_time": "2026-06-18T23:59:59+00:00",
                            "open_midpoint": "1.14500",
                            "high_midpoint": "1.15000",
                            "low_midpoint": "1.14300",
                            "close_midpoint": "1.14800",
                            "close_bid": "1.14793",
                            "close_ask": "1.14807",
                        }
                    ],
                }
            ).encode("utf-8")

        if "/rates/candles.json" in url:
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(url).query)
            base = qs["base"][0]
            quote = qs["quote"][0]
            sym = f"{base}/{quote}"
            start, drift = specs.get(sym, (1.1000, 0.0005))
            spread = 0.012 if quote == "JPY" else 0.00012
            t0 = datetime(2026, 4, 15, 0, 0, tzinfo=timezone.utc)
            quotes = []
            price = start
            for i in range(60):
                o = price
                c = price + drift
                h = max(o, c) + (spread * 4)
                l = min(o, c) - (spread * 4)
                day = t0 + timedelta(days=i)
                quotes.append(
                    {
                        "open_time": day.isoformat(),
                        "close_time": (day + timedelta(hours=23, minutes=59)).isoformat(),
                        "open_midpoint": f"{o:.5f}",
                        "high_midpoint": f"{h:.5f}",
                        "low_midpoint": f"{l:.5f}",
                        "close_midpoint": f"{c:.5f}",
                        "close_bid": f"{c:.5f}",
                        "close_ask": f"{(c + spread):.5f}",
                    }
                )
                price = c
            return 200, json.dumps({"meta": {"request_time": "2026-06-18T00:00:00+00:00"}, "quotes": quotes}).encode(
                "utf-8"
            )
        return 404, b'{"message":"Not found"}'

    return mock_http


class TestOandaLiveAdapters(unittest.TestCase):
    def test_runtime_has_zero_hardcoded_figures_before_api_sync(self) -> None:
        settings = PlatformSettings(
            paystack=PaystackConfig(),
            smtp=SmtpConfig(),
            google_auth=GoogleAuthConfig(),
            oanda=OandaConfig(environment="live", api_token="", account_id=""),
        )
        rt = MultiUserTradingRuntime(db_path=":memory:", settings=settings)
        try:
            self.assertEqual(rt.ticks, {})
            self.assertEqual(rt.candles_by_pair, {})
            self.assertEqual(rt.sentiments, {})
            self.assertEqual(rt.market_data_source, "DISCONNECTED")

            user, _ = rt.register_user("nohardcode@example.com", "No Hardcode", "StrongPass99!", True)
            snap = rt.get_snapshot(user)
            self.assertEqual(snap["markets"], [])
            self.assertFalse(snap["broker"]["market_data_connected"])
        finally:
            rt.close()

    def test_oanda_v20_full_live_broker_and_market_data_cycle(self) -> None:
        def mock_v20_http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int):
            self.assertEqual(headers["Authorization"], "Bearer v20-live-token")
            if url.endswith("/accounts"):
                return 200, json.dumps({"accounts": [{"id": "001-004-9999999-001"}]}).encode("utf-8")
            if url.endswith("/summary"):
                return 200, json.dumps(
                    {
                        "account": {
                            "id": "001-004-9999999-001",
                            "currency": "USD",
                            "balance": "5000.00",
                            "NAV": "5012.50",
                            "unrealizedPL": "12.50",
                            "pl": "140.00",
                            "marginUsed": "120.00",
                            "marginAvailable": "4892.50",
                            "openTradeCount": 1,
                        }
                    }
                ).encode("utf-8")
            if "/pricing?" in url:
                return 200, json.dumps(
                    {
                        "prices": [
                            {
                                "instrument": "EUR_USD",
                                "time": "2026-06-18T12:00:00.123456789Z",
                                "closeoutBid": "1.14810",
                                "closeoutAsk": "1.14822",
                            }
                        ]
                    }
                ).encode("utf-8")
            if "/candles?" in url:
                return 200, json.dumps(
                    {
                        "candles": [
                            {
                                "time": "2026-06-18T11:00:00Z",
                                "volume": 1240,
                                "mid": {"o": "1.14700", "h": "1.14900", "l": "1.14650", "c": "1.14810"},
                            }
                        ]
                    }
                ).encode("utf-8")
            if "/positionBook" in url:
                return 200, json.dumps(
                    {
                        "positionBook": {
                            "time": "2026-06-18T12:00:00Z",
                            "buckets": [
                                {"price": "1.1480", "longCountPercent": "36.5", "shortCountPercent": "13.5"},
                                {"price": "1.1490", "longCountPercent": "33.5", "shortCountPercent": "16.5"},
                            ],
                        }
                    }
                ).encode("utf-8")
            if method == "POST" and url.endswith("/orders"):
                req_json = json.loads((body or b"{}").decode("utf-8"))
                self.assertEqual(req_json["order"]["instrument"], "EUR_USD")
                self.assertEqual(req_json["order"]["units"], "1000")
                return 201, json.dumps(
                    {
                        "orderFillTransaction": {
                            "id": "8801",
                            "time": "2026-06-18T12:01:00Z",
                            "price": "1.14822",
                            "units": "1000",
                            "tradeOpened": {"tradeID": "8801", "initialMarginRequired": "38.27"},
                        }
                    }
                ).encode("utf-8")
            if method == "GET" and url.endswith("/openTrades"):
                return 200, json.dumps(
                    {
                        "trades": [
                            {
                                "id": "8801",
                                "instrument": "EUR_USD",
                                "price": "1.14822",
                                "currentUnits": "1000",
                                "marginUsed": "38.27",
                                "unrealizedPL": "4.60",
                                "openTime": "2026-06-18T12:01:00Z",
                                "stopLossOrder": {"price": "1.14572"},
                                "takeProfitOrder": {"price": "1.15322"},
                                "clientExtensions": {"id": "idem-1", "tag": "770100", "comment": "bot:bot-1"},
                            }
                        ]
                    }
                ).encode("utf-8")
            if method == "PUT" and url.endswith("/trades/8801/orders"):
                return 200, json.dumps({"stopLossOrderTransaction": {"id": "8802"}}).encode("utf-8")
            if method == "PUT" and url.endswith("/trades/8801/close"):
                return 200, json.dumps(
                    {
                        "orderFillTransaction": {
                            "id": "8803",
                            "instrument": "EUR_USD",
                            "price": "1.15022",
                            "units": "-1000",
                            "pl": "2.00",
                            "time": "2026-06-18T12:30:00Z",
                        }
                    }
                ).encode("utf-8")
            return 404, b'{"errorMessage":"Not found"}'

        adapter = OandaBrokerAdapter(api_token="v20-live-token", practice=False, http_fn=mock_v20_http)
        self.assertTrue(adapter.health_check())
        self.assertEqual(adapter.account_id, "001-004-9999999-001")

        summary = adapter.get_account_summary()
        self.assertEqual(summary["balance"], 5000.0)

        ticks = adapter.get_latest_ticks(["EUR/USD"])
        self.assertAlmostEqual(ticks["EUR/USD"].bid, 1.14810)
        self.assertAlmostEqual(ticks["EUR/USD"].spread_pips, 1.2)

        candles = adapter.get_candles("EUR/USD", "H1", count=1)
        self.assertEqual(len(candles), 1)
        self.assertAlmostEqual(candles[0].close, 1.14810)

        sent = adapter.get_sentiment("EUR/USD")
        self.assertIsNotNone(sent)
        assert sent is not None
        self.assertAlmostEqual(sent.long_pct, 70.0)
        self.assertAlmostEqual(sent.short_pct, 30.0)

        order = adapter.place_order(
            OrderRequest(
                bot_id="bot-1",
                magic_number=770100,
                idempotency_key="idem-1",
                symbol="EUR/USD",
                side=TradeSide.BUY,
                lot_size=0.01,
                stop_loss=1.14572,
                take_profit=1.15322,
                margin_locked=Decimal("38.27"),
                tick=ticks["EUR/USD"],
            )
        )
        self.assertEqual(order.broker_order_id, "8801")
        open_pos = adapter.list_open_positions(770100)
        self.assertEqual(len(open_pos), 1)
        self.assertEqual(adapter.compute_floating_pnl(open_pos[0], ticks["EUR/USD"]), Decimal("4.60"))

        adapter.modify_stop_loss("8801", 1.14822, is_breakeven=True)
        closed = adapter.close_position("8801", ticks["EUR/USD"], "TP_HIT")
        self.assertEqual(closed.realized_pnl, Decimal("2.00"))

    def test_oanda_exchange_rates_api_fallback_feeds_runtime_with_zero_hardcodes(self) -> None:
        def mock_v20_401(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int):
            return 401, b'{"errorMessage":"Insufficient authorization to perform request."}'

        v20 = OandaBrokerAdapter(api_token="ex-rates-uuid-key", practice=False, http_fn=mock_v20_401)
        rates = OandaExchangeRatesClient(api_key="ex-rates-uuid-key", http_fn=make_mock_oanda_exchange_rates_http())
        rt = MultiUserTradingRuntime(db_path=":memory:", oanda_broker=v20, oanda_rates_client=rates)
        try:
            res = rt.sync_live_market_data(force=True)
            self.assertTrue(res["synced"])
            self.assertEqual(res["source"], "OANDA Exchange Rates API v2")
            self.assertEqual(len(rt.ticks), 8)
            self.assertEqual(rt.sentiments, {})  # Zero fake retail percentages!

            user, _ = rt.register_user("oanda@example.com", "Oanda User", "StrongPass99!", True)
            rt.submit_kyc(user, "PASSPORT", "P55443322", "United Kingdom", "1990-02-02", "10 High St, London")
            rt.deposit_wallet(user, Decimal("1000.00"), "CARD")
            prm = rt.prompt_bot(user, "Trade $500 from my wallet on EUR/USD and GBP/USD")
            self.assertTrue(prm["ok"])
            snap = rt.get_snapshot(user)
            self.assertEqual(snap["broker"]["market_data_source"], "OANDA Exchange Rates API v2")
            self.assertEqual(len(snap["markets"]), 8)
            self.assertGreaterEqual(len(snap["open_positions"]), 1)
        finally:
            rt.close()


if __name__ == "__main__":
    unittest.main()
