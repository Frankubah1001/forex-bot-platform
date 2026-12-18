from __future__ import annotations

from decimal import Decimal
import hashlib
import hmac
import io
import json
import re
import unittest

from forex_bot.payments.paystack import PaystackClient, PaystackTransferDisabledError
from forex_bot.shared.config import GoogleAuthConfig, PaystackConfig, PlatformSettings, SmtpConfig
from forex_bot.users.email_auth import GmailAuthService, SmtpEmailService, SmtpNotConfiguredError
from forex_bot.web.server import MultiUserTradingRuntime, create_handler


class _FakeSmtpClient:
    sent_messages: list[dict] = []

    def __init__(self, host: str, port: int, timeout: int) -> None:
        self.host = host
        self.port = port
        self.started_tls = False
        self.logged_in_user = ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def ehlo(self) -> None:
        pass

    def starttls(self, context=None) -> None:
        self.started_tls = True

    def login(self, user: str, password: str) -> None:
        self.logged_in_user = user

    def send_message(self, msg) -> None:
        self.sent_messages.append(
            {
                "to": msg["To"],
                "from": msg["From"],
                "subject": msg["Subject"],
                "body": msg.get_body(preferencelist=("plain",)).get_content(),
                "host": self.host,
                "port": self.port,
                "tls": self.started_tls,
            }
        )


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
    raw_body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    if raw_body:
        hdrs.setdefault("Content-Type", "application/json")
        hdrs["Content-Length"] = str(len(raw_body))
    req_lines = [f"{method} {path} HTTP/1.1", "Host: localhost"]
    for k, v in hdrs.items():
        req_lines.append(f"{k}: {v}")
    raw_req = ("\r\n".join(req_lines) + "\r\n\r\n").encode("utf-8") + raw_body
    sock = _FakeSocket(raw_req)
    handler_cls(sock, ("127.0.0.1", 0), None)
    head, _, resp_body = sock.response_bytes.partition(b"\r\n\r\n")
    lines = head.decode("utf-8").split("\r\n")
    status_code = int(lines[0].split(" ")[1])
    resp_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status_code, resp_headers, resp_body


class TestPaystackAndGmailAuth(unittest.TestCase):
    def setUp(self) -> None:
        _FakeSmtpClient.sent_messages = []

    def _make_runtime(self, smtp_configured: bool = True, google_client_id: str = "") -> MultiUserTradingRuntime:
        ps_cfg = PaystackConfig(
            environment="live",
            transfers_enabled=False,
            public_key="pk_live_unit_test_public",
            secret_key="sk_live_unit_test_secret",
            currency="NGN",
            ngn_per_usd=Decimal("1600"),
        )
        smtp_cfg = SmtpConfig(
            host="smtp.gmail.com",
            port=587,
            use_tls=True,
            username="bot.sender@gmail.com" if smtp_configured else "",
            password="app-password-16ch" if smtp_configured else "",
            from_name="Forex Bot Platform",
            from_email="bot.sender@gmail.com" if smtp_configured else "",
        )
        settings = PlatformSettings(
            paystack=ps_cfg,
            smtp=smtp_cfg,
            google_auth=GoogleAuthConfig(client_id=google_client_id),
        )

        def mock_paystack_http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: int):
            self.assertEqual(headers["Authorization"], "Bearer sk_live_unit_test_secret")
            if url.endswith("/transaction/initialize"):
                req_json = json.loads((body or b"{}").decode("utf-8"))
                return 200, json.dumps(
                    {
                        "status": True,
                        "message": "Authorization URL created",
                        "data": {
                            "authorization_url": f"https://checkout.paystack.com/{req_json['reference']}",
                            "access_code": "acc_live_123",
                            "reference": req_json["reference"],
                        },
                    }
                ).encode("utf-8")
            if "/transaction/verify/" in url:
                ref = url.rsplit("/", 1)[-1]
                return 200, json.dumps(
                    {
                        "status": True,
                        "message": "Verification successful",
                        "data": {
                            "status": "success",
                            "reference": ref,
                            "amount": 16000000,  # 160,000 NGN = $100 USD
                            "currency": "NGN",
                            "channel": "card",
                            "gateway_response": "Successful",
                            "paid_at": "2026-12-18T15:30:00Z",
                            "customer": {"email": "trader.gmail@gmail.com"},
                            "metadata": {"amount_usd": "100.00"},
                        },
                    }
                ).encode("utf-8")
            return 404, b'{"status": false, "message": "Not found"}'

        ps_client = PaystackClient(ps_cfg, http_fn=mock_paystack_http)
        email_svc = SmtpEmailService(smtp_cfg, smtp_factory=_FakeSmtpClient)

        def mock_google_fetch(url: str, timeout: int = 8) -> bytes:
            return json.dumps(
                {
                    "aud": google_client_id,
                    "email": "oauth.user@gmail.com",
                    "email_verified": "true",
                    "name": "OAuth Trader",
                }
            ).encode("utf-8")

        rt = MultiUserTradingRuntime(
            db_path=":memory:",
            settings=settings,
            paystack_client=ps_client,
            email_service=email_svc,
        )
        rt.gmail_auth = GmailAuthService(
            auth_service=rt.auth_service,
            email_service=email_svc,
            google_config=settings.google_auth,
            google_fetch_fn=mock_google_fetch,
        )
        return rt

    def test_public_status_never_exposes_secret_keys_or_smtp_password(self) -> None:
        rt = self._make_runtime()
        try:
            ps = rt.paystack.public_status()
            self.assertTrue(ps["configured"])
            self.assertEqual(ps["environment"], "live")
            self.assertFalse(ps["transfers_enabled"])
            self.assertEqual(ps["public_key"], "pk_live_unit_test_public")
            self.assertNotIn("secret_key", ps)
            self.assertNotIn("sk_live_unit_test_secret", json.dumps(ps))

            sm = rt.email_service.public_status()
            self.assertTrue(sm["configured"])
            self.assertNotIn("password", sm)
            self.assertNotIn("app-password-16ch", json.dumps(sm))
        finally:
            rt.close()

    def test_gmail_smtp_missing_config_raises_clean_error(self) -> None:
        rt = self._make_runtime(smtp_configured=False)
        try:
            with self.assertRaises(SmtpNotConfiguredError):
                rt.request_gmail_otp("newuser@gmail.com", "New User", True)
        finally:
            rt.close()

    def test_end_to_end_gmail_otp_register_login_kyc_paystack_live_and_webhook(self) -> None:
        rt = self._make_runtime(smtp_configured=True, google_client_id="google-client-123.apps.googleusercontent.com")
        handler_cls = create_handler(rt)

        def post_json(path: str, body: dict, cookie: str | None = None):
            hdrs = {"Cookie": cookie} if cookie else {}
            code, resp_hdrs, raw = _dispatch_http(handler_cls, "POST", path, json.dumps(body).encode("utf-8"), hdrs)
            return code, resp_hdrs, json.loads(raw.decode("utf-8"))

        try:
            # 1. Request Gmail OTP for new user registration
            code, _, req_res = post_json(
                "/api/auth/gmail/request-code",
                {
                    "email": "trader.gmail@gmail.com",
                    "full_name": "Gmail Trader",
                    "accept_risk_disclosure": True,
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(req_res["mode"], "register")
            self.assertEqual(len(_FakeSmtpClient.sent_messages), 1)
            sent = _FakeSmtpClient.sent_messages[0]
            self.assertEqual(sent["host"], "smtp.gmail.com")
            self.assertEqual(sent["port"], 587)
            self.assertTrue(sent["tls"])
            otp_match = re.search(r"\b(\d{6})\b", sent["body"])
            self.assertIsNotNone(otp_match)
            assert otp_match is not None
            otp_code = otp_match.group(1)

            # Wrong code rejected
            bad_code, _, _ = post_json(
                "/api/auth/gmail/verify-code",
                {"challenge_id": req_res["challenge_id"], "code": "000000"},
            )
            self.assertEqual(bad_code, 401)

            # Valid code registers user + sets session cookie
            code, hdrs, ver_res = post_json(
                "/api/auth/gmail/verify-code",
                {"challenge_id": req_res["challenge_id"], "code": otp_code},
            )
            self.assertEqual(code, 201)
            self.assertTrue(ver_res["is_new_user"])
            self.assertTrue(ver_res["user"]["email_verified"])
            self.assertEqual(ver_res["user"]["auth_provider"], "gmail_smtp")
            cookie = hdrs["set-cookie"].split(";")[0]

            # 2. Complete KYC
            code, _, _ = post_json(
                "/api/kyc/submit",
                {
                    "document_type": "PASSPORT",
                    "document_number": "P88776655",
                    "country": "Nigeria",
                    "date_of_birth": "1993-04-12",
                    "residential_address": "14 Victoria Island, Lagos",
                },
                cookie=cookie,
            )
            self.assertEqual(code, 200)

            # 3. Initialize Paystack Live Checkout ($100 USD -> 160,000 NGN = 16,000,000 kobo)
            code, _, init_res = post_json(
                "/api/payments/paystack/initialize",
                {"amount": 100, "currency": "NGN"},
                cookie=cookie,
            )
            self.assertEqual(code, 200)
            self.assertEqual(init_res["environment"], "live")
            self.assertEqual(init_res["amount_subunits"], 16000000)
            self.assertEqual(init_res["public_key"], "pk_live_unit_test_public")
            ref = init_res["reference"]

            # 4. Verify Paystack Live Transaction -> credits $100 USD + sends SMTP receipt
            code, _, pv_res = post_json(
                "/api/payments/paystack/verify",
                {"reference": ref},
                cookie=cookie,
            )
            self.assertEqual(code, 200)
            self.assertEqual(pv_res["credited_usd"], 100.0)
            self.assertEqual(pv_res["total_balance"], 100.0)
            self.assertFalse(pv_res["already_credited"])
            self.assertEqual(len(_FakeSmtpClient.sent_messages), 2)  # OTP + deposit receipt

            # 5. Webhook with invalid HMAC signature -> 401
            webhook_payload = json.dumps(
                {
                    "event": "charge.success",
                    "data": {
                        "reference": ref,
                        "amount": 16000000,
                        "currency": "NGN",
                        "channel": "card",
                        "customer": {"email": "trader.gmail@gmail.com"},
                        "metadata": {"amount_usd": "100.00"},
                    },
                }
            ).encode("utf-8")
            bad_wh_code, _, _ = _dispatch_http(
                handler_cls,
                "POST",
                "/api/payments/paystack/webhook",
                webhook_payload,
                {"X-Paystack-Signature": "invalid-signature"},
            )
            self.assertEqual(bad_wh_code, 401)

            # 6. Webhook with valid HMAC-SHA512 signature for same ref -> idempotent (NO double credit!)
            valid_sig = hmac.new(b"sk_live_unit_test_secret", webhook_payload, hashlib.sha512).hexdigest()
            wh_code, _, wh_raw = _dispatch_http(
                handler_cls,
                "POST",
                "/api/payments/paystack/webhook",
                webhook_payload,
                {"X-Paystack-Signature": valid_sig},
            )
            self.assertEqual(wh_code, 200)
            wh_data = json.loads(wh_raw.decode("utf-8"))
            self.assertTrue(wh_data["already_credited"])
            self.assertEqual(wh_data["total_balance"], 100.0)

            # 7. Automated Paystack transfer withdrawal is strictly blocked when PAYSTACK_TRANSFERS_ENABLED=false
            wd_code, _, wd_err = post_json(
                "/api/wallet/withdraw",
                {"amount": 20, "channel": "PAYSTACK_TRANSFER"},
                cookie=cookie,
            )
            self.assertEqual(wd_code, 403)
            self.assertIn("PAYSTACK_TRANSFERS_ENABLED=false", wd_err["error"])

            # 8. Google OAuth ID-token login/registration works cleanly
            g_code, _, g_res = post_json("/api/auth/google", {"id_token": "fake-valid-google-jwt"})
            self.assertEqual(g_code, 201)
            self.assertEqual(g_res["user"]["email"], "oauth.user@gmail.com")
            self.assertEqual(g_res["user"]["auth_provider"], "google_oauth")
        finally:
            rt.close()

    def test_paystack_transfer_guard_direct(self) -> None:
        cfg = PaystackConfig(environment="live", transfers_enabled=False, public_key="pk_live_x", secret_key="sk_live_x")
        client = PaystackClient(cfg)
        with self.assertRaises(PaystackTransferDisabledError):
            client.initiate_transfer(Decimal("50.00"), recipient_code="RCP_123")


if __name__ == "__main__":
    unittest.main()
