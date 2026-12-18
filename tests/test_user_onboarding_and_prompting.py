from __future__ import annotations

from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest

from forex_bot.core.prompt_parser import BotPromptInterpreter
from forex_bot.execution.oanda_adapter import OandaBrokerAdapter, OandaExchangeRatesClient
from forex_bot.shared.models import BotState, KycStatus, LotTier, SentimentMode
from forex_bot.users.service import AuthenticationError, KycRequiredError, RegistrationError
from forex_bot.wallet.ledger import InsufficientFundsError
from forex_bot.web.server import MultiUserTradingRuntime, create_handler
from test_oanda_live_adapter import make_mock_oanda_exchange_rates_http


def _make_runtime_with_mock_oanda(db_path=":memory:") -> MultiUserTradingRuntime:
    v20 = OandaBrokerAdapter(
        api_token="mock-oanda-key",
        http_fn=lambda m, u, h, b, t: (401, b'{"errorMessage":"v20 requires trading token"}'),
    )
    rates = OandaExchangeRatesClient(
        api_key="mock-oanda-key",
        http_fn=make_mock_oanda_exchange_rates_http(),
    )
    rt = MultiUserTradingRuntime(db_path=db_path, oanda_broker=v20, oanda_rates_client=rates)
    rt.sync_live_market_data(force=True)
    return rt


class _FakeSocket:
    def __init__(self, raw_request: bytes) -> None:
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def close(self) -> None:
        pass

    @property
    def response_bytes(self) -> bytes:
        return self._wfile.getvalue()


def _dispatch_http(
    handler_cls,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    payload = b""
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(payload))
    req_lines = [f"{method} {path} HTTP/1.1", "Host: localhost"]
    for k, v in hdrs.items():
        req_lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(req_lines) + "\r\n\r\n").encode("utf-8") + payload

    sock = _FakeSocket(raw_req)
    handler_cls(sock, ("127.0.0.1", 0), None)
    raw_resp = sock.response_bytes
    head, _, resp_body = raw_resp.partition(b"\r\n\r\n")
    lines = head.decode("utf-8").split("\r\n")
    status_code = int(lines[0].split(" ")[1])
    resp_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


class TestOnboardingKycWalletAndPrompting(unittest.TestCase):
    def test_prompt_interpreter_parses_capital_pairs_risk_and_controls(self) -> None:
        parser = BotPromptInterpreter()

        p1 = parser.parse(
            "Trade $500 from my wallet on EUR/USD and GBP/USD conservatively with 1% risk per trade, 20 pip SL and 45 pip TP"
        )
        self.assertEqual(p1.action, "START_TRADING")
        self.assertEqual(p1.allocate_amount, Decimal("500"))
        self.assertEqual(p1.target_pairs, ["EUR/USD", "GBP/USD"])
        self.assertEqual(p1.profile, "conservative")
        self.assertAlmostEqual(p1.risk_per_trade_pct or 0.0, 0.01)
        self.assertEqual(p1.sl_pips, 20.0)
        self.assertEqual(p1.tp_pips, 45.0)
        self.assertEqual(p1.lot_tier, LotTier.MICRO)

        p2 = parser.parse("Allocate 50% of my wallet and trade all majors with contrarian sentiment and mini lots")
        self.assertEqual(p2.action, "START_TRADING")
        self.assertIsNone(p2.allocate_amount)
        self.assertAlmostEqual(p2.allocate_pct_of_wallet or 0.0, 0.50)
        self.assertEqual(p2.sentiment_mode, SentimentMode.CONTRARIAN)
        self.assertEqual(p2.lot_tier, LotTier.MINI)
        self.assertEqual(len(p2.target_pairs or []), 8)

        self.assertEqual(parser.parse("Pause trading").action, "PAUSE")
        self.assertEqual(parser.parse("Emergency stop close all positions").action, "EMERGENCY_STOP")

        p_dealloc = parser.parse("Release $200 back to wallet")
        self.assertEqual(p_dealloc.action, "DEALLOCATE")
        self.assertEqual(p_dealloc.deallocate_amount, Decimal("200"))

        with self.assertRaises(ValueError):
            parser.parse("Trade $300 on USD/CNY")

    def test_registration_kyc_gating_wallet_funding_and_prompt_execution(self) -> None:
        runtime = _make_runtime_with_mock_oanda()

        # Validation failures
        with self.assertRaises(RegistrationError):
            runtime.register_user("bad-email", "Jane Doe", "StrongPass123", True)
        with self.assertRaises(RegistrationError):
            runtime.register_user("jane@example.com", "Jane Doe", "short", True)
        with self.assertRaises(RegistrationError):
            runtime.register_user("jane@example.com", "Jane Doe", "StrongPass123", False)

        # Register successfully
        user, token = runtime.register_user("jane@example.com", "Jane Doe", "StrongPass123", True)
        self.assertEqual(user.kyc_status, KycStatus.UNVERIFIED)
        self.assertIsNotNone(runtime.auth_service.get_user_by_token(token))

        # Blocked before KYC
        with self.assertRaises(KycRequiredError):
            runtime.deposit_wallet(user, Decimal("1000.00"))
        with self.assertRaises(KycRequiredError):
            runtime.prompt_bot(user, "Trade $500 on EUR/USD")

        # Underage KYC rejected
        with self.assertRaises(ValueError):
            runtime.submit_kyc(
                user=user,
                document_type="PASSPORT",
                document_number="P99887766",
                country="United Kingdom",
                date_of_birth="2015-05-01",
                residential_address="221B Baker Street, London",
            )

        # Complete KYC
        verified_user = runtime.submit_kyc(
            user=user,
            document_type="PASSPORT",
            document_number="P99887766",
            country="United Kingdom",
            date_of_birth="1994-06-15",
            residential_address="221B Baker Street, London",
        )
        self.assertEqual(verified_user.kyc_status, KycStatus.VERIFIED)

        # Cannot prompt bot to trade with $0 wallet
        with self.assertRaises(InsufficientFundsError):
            runtime.prompt_bot(verified_user, "Trade my wallet funds on EUR/USD")

        # Deposit $1,500 into wallet
        dep = runtime.deposit_wallet(verified_user, Decimal("1500.00"), method="PAYSTACK")
        self.assertEqual(dep["total_balance"], 1500.0)
        self.assertEqual(dep["available_for_withdrawal"], 1500.0)

        # Prompt bot to trade $600 from wallet on EUR/USD and GBP/USD
        res = runtime.prompt_bot(
            verified_user,
            "Trade $600 from my wallet on EUR/USD and GBP/USD with 1.5% risk per trade, 25 pip SL, 50 pip TP",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], BotState.ACTIVE.value)

        snap = runtime.get_snapshot(verified_user)
        self.assertEqual(snap["wallet"]["total_balance"], 1500.0)
        self.assertEqual(snap["wallet"]["allocated_capital"], 600.0)
        self.assertEqual(snap["wallet"]["available_for_withdrawal"], 900.0)
        self.assertEqual(snap["bot"]["target_pairs"], ["EUR/USD", "GBP/USD"])
        self.assertGreaterEqual(len(snap["open_positions"]), 1)
        self.assertGreater(snap["wallet"]["locked_margin"], 0.0)
        self.assertEqual(len(snap["prompts"]), 1)
        self.assertGreaterEqual(len(snap["wallet"]["ledger"]), 3)

        # Cannot withdraw funds allocated to bot
        with self.assertRaises(InsufficientFundsError):
            runtime.withdraw_wallet(verified_user, Decimal("1000.00"))

        # Emergency stop via prompt closes open trades and unlocks margin
        stop_res = runtime.prompt_bot(verified_user, "Emergency stop all positions now")
        self.assertEqual(stop_res["state"], BotState.IDLE.value)
        snap_after = runtime.get_snapshot(verified_user)
        self.assertEqual(len(snap_after["open_positions"]), 0)
        self.assertEqual(snap_after["wallet"]["locked_margin"], 0.0)
        runtime.close()

    def test_multi_user_isolation_and_sqlite_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "platform.db"
            rt1 = MultiUserTradingRuntime(db_path=db_file)

            u1, tok1 = rt1.register_user("alice@example.com", "Alice Smith", "AlicePass99!", True)
            u2, _ = rt1.register_user("bob@example.com", "Bob Jones", "BobPass99!", True)

            rt1.submit_kyc(u1, "NATIONAL_ID", "NID-445566", "Canada", "1990-01-10", "100 King St W, Toronto")
            rt1.deposit_wallet(u1, Decimal("1200.00"), "CARD")
            rt1.prompt_bot(u1, "Trade $500 from my wallet on EUR/USD conservatively")

            # Bob is still UNVERIFIED with $0 balance and separate magic number
            snap2 = rt1.get_snapshot(u2)
            self.assertEqual(snap2["user"]["kyc_status"], "UNVERIFIED")
            self.assertEqual(snap2["wallet"]["total_balance"], 0.0)
            self.assertEqual(len(snap2["open_positions"]), 0)
            self.assertNotEqual(rt1.get_snapshot(u1)["bot"]["magic_number"], snap2["bot"]["magic_number"])
            assert rt1.store is not None
            rt1.store.close()

            # Restart runtime from same SQLite DB
            rt2 = MultiUserTradingRuntime(db_path=db_file)
            restored_u1 = rt2.auth_service.get_user_by_token(tok1)
            self.assertIsNotNone(restored_u1)
            assert restored_u1 is not None
            self.assertEqual(restored_u1.kyc_status, KycStatus.VERIFIED)

            # Login still works after restart
            logged_in_u1, _ = rt2.login_user("alice@example.com", "AlicePass99!")
            self.assertEqual(logged_in_u1.user_id, u1.user_id)
            with self.assertRaises(AuthenticationError):
                rt2.login_user("alice@example.com", "WrongPassword")

            restored_snap = rt2.get_snapshot(restored_u1)
            self.assertEqual(restored_snap["wallet"]["total_balance"], 1200.0)
            self.assertEqual(restored_snap["wallet"]["allocated_capital"], 500.0)
            self.assertEqual(restored_snap["bot"]["target_pairs"], ["EUR/USD"])
            self.assertEqual(len(restored_snap["prompts"]), 1)
            assert rt2.store is not None
            rt2.store.close()

    def test_http_end_to_end_register_kyc_fund_and_prompt_flow(self) -> None:
        runtime = _make_runtime_with_mock_oanda()
        handler_cls = create_handler(runtime)

        def call_json(
            method: str,
            path: str,
            body: dict | None = None,
            cookie: str | None = None,
            token: str | None = None,
        ) -> tuple[int, dict[str, str], dict]:
            headers: dict[str, str] = {}
            if cookie:
                headers["Cookie"] = cookie
            if token:
                headers["Authorization"] = f"Bearer {token}"
            code, resp_headers, raw_body = _dispatch_http(handler_cls, method, path, body, headers)
            return code, resp_headers, json.loads(raw_body.decode("utf-8"))

        try:
            # 0. HTML dashboard & schema explorer serve cleanly (schema link hidden from user UI)
            code, _, html_body = _dispatch_http(handler_cls, "GET", "/")
            self.assertEqual(code, 200)
            self.assertIn(b"Prompt Bot to Trade", html_body)
            self.assertNotIn(b"/schema", html_body)
            self.assertNotIn(b"DB Schema", html_body)

            code, _, schema_html = _dispatch_http(handler_cls, "GET", "/schema")
            self.assertEqual(code, 200)
            self.assertIn(b"Database Schema Explorer", schema_html)

            code, _, schema_json = call_json("GET", "/api/schema")
            self.assertEqual(code, 200)
            pg_table_names = {t["name"] for t in schema_json["postgres"]["tables"]}
            self.assertTrue({"users", "kyc_submissions", "wallets", "ledger_entries", "bot_instances", "bot_prompts"}.issubset(pg_table_names))
            sq_table_names = {t["name"] for t in schema_json["sqlite"]["tables"]}
            self.assertTrue({"users", "sessions", "wallets", "ledger_entries", "bot_configs", "bot_prompts"}.issubset(sq_table_names))

            # 1. Unauthenticated /api/state -> 401
            code, _, _ = call_json("GET", "/api/state")
            self.assertEqual(code, 401)

            # 2. Register -> 201 + HttpOnly session cookie + token
            code, hdrs, reg = call_json(
                "POST",
                "/api/auth/register",
                {
                    "full_name": "Sam Trader",
                    "email": "sam@example.com",
                    "password": "MyPassword2026",
                    "accept_risk_disclosure": True,
                },
            )
            self.assertEqual(code, 201)
            self.assertIn("fbp_session=", hdrs.get("set-cookie", ""))
            session_cookie = hdrs["set-cookie"].split(";")[0]
            self.assertEqual(reg["user"]["kyc_status"], "UNVERIFIED")

            # 2b. /api/auth/me works via cookie
            code, _, me = call_json("GET", "/api/auth/me", cookie=session_cookie)
            self.assertEqual(code, 200)
            self.assertTrue(me["authenticated"])
            self.assertEqual(me["user"]["email"], "sam@example.com")

            # 3. Deposit before KYC -> 403
            code, _, _ = call_json(
                "POST",
                "/api/wallet/deposit",
                {"amount": 1000, "method": "CARD"},
                cookie=session_cookie,
            )
            self.assertEqual(code, 403)

            # 4. Submit KYC -> 200 VERIFIED (with masked document number)
            code, _, kyc = call_json(
                "POST",
                "/api/kyc/submit",
                {
                    "document_type": "DRIVERS_LICENSE",
                    "document_number": "DL-99228811",
                    "country": "United States",
                    "date_of_birth": "1992-08-20",
                    "residential_address": "500 Market St, San Francisco, CA",
                },
                cookie=session_cookie,
            )
            self.assertEqual(code, 200)
            self.assertEqual(kyc["user"]["kyc_status"], "VERIFIED")
            self.assertEqual(kyc["user"]["kyc_submission"]["document_number_masked"], "*******8811")

            # 5. Deposit $1,000 -> 200
            code, _, dep = call_json(
                "POST",
                "/api/wallet/deposit",
                {"amount": 1000, "method": "BANK_TRANSFER"},
                cookie=session_cookie,
            )
            self.assertEqual(code, 200)
            self.assertEqual(dep["total_balance"], 1000.0)

            # 6. Prompt bot to trade $400 -> 200 ACTIVE
            code, _, prm = call_json(
                "POST",
                "/api/bot/prompt",
                {"prompt": "Trade $400 from my wallet on EUR/USD and USD/JPY with 1% risk"},
                cookie=session_cookie,
            )
            self.assertEqual(code, 200)
            self.assertEqual(prm["state"], "ACTIVE")

            # 7. Fetch live user state -> reflects wallet, KYC, prompt, and active bot
            code, _, state = call_json("GET", "/api/state", cookie=session_cookie)
            self.assertEqual(code, 200)
            self.assertTrue(state["onboarding"]["kyc_verified"])
            self.assertTrue(state["onboarding"]["wallet_funded"])
            self.assertTrue(state["onboarding"]["bot_active"])
            self.assertEqual(state["wallet"]["allocated_capital"], 400.0)
            self.assertEqual(state["wallet"]["available_for_withdrawal"], 600.0)
            self.assertEqual(state["bot"]["target_pairs"], ["EUR/USD", "USD/JPY"])
            self.assertGreaterEqual(len(state["open_positions"]), 1)
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
