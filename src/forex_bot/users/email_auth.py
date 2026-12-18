from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
import hashlib
import hmac
import json
import re
import secrets
import smtplib
import ssl
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid

from forex_bot.shared.config import GoogleAuthConfig, SmtpConfig
from forex_bot.users.service import AuthenticationError, RegistrationError, UserAuthKycService
from forex_bot.wallet.ledger import WalletAccount


class SmtpNotConfiguredError(Exception):
    """Raised when Gmail SMTP delivery is attempted without SMTP credentials."""


class SmtpDeliveryError(Exception):
    """Raised when SMTP login or message transmission fails."""


@dataclass
class EmailOtpChallenge:
    challenge_id: str
    email: str
    mode: str  # register | login
    full_name: str
    accept_risk_disclosure: bool
    code_hash: str
    salt: str
    expires_at: datetime
    attempts: int = 0
    max_attempts: int = 5
    consumed: bool = False


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SmtpFactory = Callable[[str, int, int], Any]
GoogleTokenFetchFn = Callable[[str, int], bytes]


def _default_google_fetch(url: str, timeout: int = 8) -> bytes:
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "ForexBotPlatform/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _hash_otp(code: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{code.strip()}".encode("utf-8")).hexdigest()


def _mask_email(addr: str) -> str:
    if "@" not in addr:
        return ""
    local, domain = addr.split("@", 1)
    if len(local) <= 2:
        return f"{local[0]}***@{domain}" if local else f"***@{domain}"
    return f"{local[:2]}***@{domain}"


class SmtpEmailService:
    """Zero-dependency Gmail / standard SMTP email sender supporting STARTTLS (587) and SSL (465)."""

    def __init__(
        self,
        config: SmtpConfig,
        smtp_factory: SmtpFactory | None = None,
        timeout: int = 12,
    ) -> None:
        self.config = config
        self.smtp_factory = smtp_factory
        self.timeout = timeout

    def configure(
        self,
        host: str | None = None,
        port: int | None = None,
        use_tls: bool | None = None,
        username: str | None = None,
        password: str | None = None,
        from_name: str | None = None,
        from_email: str | None = None,
    ) -> None:
        if host is not None and host.strip():
            self.config.host = host.strip()
        if port is not None:
            self.config.port = int(port)
        if use_tls is not None:
            self.config.use_tls = bool(use_tls)
        if username is not None and username.strip():
            self.config.username = username.strip()
        if password is not None and password.strip():
            self.config.password = password.strip()
        if from_name is not None and from_name.strip():
            self.config.from_name = from_name.strip()
        if from_email is not None and from_email.strip():
            self.config.from_email = from_email.strip()

    def send_email(self, to_email: str, subject: str, text_body: str, html_body: str | None = None) -> None:
        if not self.config.is_configured:
            raise SmtpNotConfiguredError(
                "Gmail SMTP is not configured. Set SMTP_USERNAME and your 16-character Gmail App Password "
                "in SMTP_PASSWORD (via .env or the Gmail SMTP Settings panel)."
            )

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{self.config.from_name} <{self.config.effective_from_email}>"
        msg["To"] = to_email.strip().lower()
        msg.set_content(text_body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")

        context = ssl.create_default_context()
        try:
            if self.smtp_factory is not None:
                client = self.smtp_factory(self.config.host, self.config.port, self.timeout)
            elif self.config.port == 465:
                client = smtplib.SMTP_SSL(self.config.host, self.config.port, timeout=self.timeout, context=context)
            else:
                client = smtplib.SMTP(self.config.host, self.config.port, timeout=self.timeout)

            with client as server:
                server.ehlo()
                if self.config.use_tls and self.config.port != 465:
                    server.starttls(context=context)
                    server.ehlo()
                server.login(self.config.username, self.config.password)
                server.send_message(msg)
        except SmtpNotConfiguredError:
            raise
        except Exception as exc:
            raise SmtpDeliveryError(f"Failed to send email via SMTP ({self.config.host}:{self.config.port}): {exc}") from exc

    def send_gmail_otp(self, to_email: str, code: str, mode: str, full_name: str = "") -> None:
        action_label = "Sign In" if mode == "login" else "Complete Registration"
        greeting = f"Hi {full_name}," if full_name else "Hi Trader,"
        subject = f"{code} is your Forex Bot Platform {action_label} code"
        text_body = (
            f"{greeting}\n\n"
            f"Your Forex Bot Platform Gmail verification code to {action_label.lower()} is:\n\n"
            f"    {code}\n\n"
            f"This code expires in 10 minutes. If you did not request this code, you can safely ignore this email.\n"
        )
        html_body = f"""
        <div style="font-family:Inter,Arial,sans-serif;max-width:520px;margin:0 auto;padding:24px;background:#0b0f17;color:#e6edf7;border-radius:12px;border:1px solid #243047;">
          <h2 style="margin:0 0 12px;color:#22c55e;">Forex Bot Platform</h2>
          <p style="margin:0 0 14px;color:#cbd5e1;">{greeting} Use the verification code below to <strong>{action_label.lower()}</strong> with your Gmail account:</p>
          <div style="font-size:32px;font-weight:700;letter-spacing:8px;text-align:center;padding:16px;background:#121826;border:1px solid #3b82f6;border-radius:10px;color:#ffffff;font-family:monospace;">
            {code}
          </div>
          <p style="margin:14px 0 0;font-size:12px;color:#8fa0bd;">Expires in 10 minutes. Never share this code with anyone.</p>
        </div>
        """
        self.send_email(to_email, subject, text_body, html_body)

    def send_deposit_receipt(self, to_email: str, full_name: str, amount_usd: Decimal, reference: str) -> None:
        if not self.config.is_configured:
            return
        subject = f"Wallet Funded: +${amount_usd:.2f} USD ({reference})"
        text_body = (
            f"Hi {full_name},\n\n"
            f"Your Paystack payment ({reference}) has been verified and ${amount_usd:.2f} USD has been credited to your Forex Bot Platform wallet.\n"
            f"You can now allocate funds and prompt your bot to trade.\n"
        )
        try:
            self.send_email(to_email, subject, text_body)
        except Exception:
            pass  # Receipt emails should never fail an already-verified deposit

    def public_status(self) -> dict[str, Any]:
        return {
            "configured": self.config.is_configured,
            "host": self.config.host,
            "port": self.config.port,
            "use_tls": self.config.use_tls,
            "username_masked": _mask_email(self.config.username) if self.config.username else "",
            "from_email": self.config.effective_from_email,
        }


class GmailAuthService:
    """Enables Gmail registration and login via Gmail SMTP OTP verification and optional Google OAuth ID tokens."""

    OTP_TTL_MINUTES = 10

    def __init__(
        self,
        auth_service: UserAuthKycService,
        email_service: SmtpEmailService,
        google_config: GoogleAuthConfig | None = None,
        google_fetch_fn: GoogleTokenFetchFn = _default_google_fetch,
    ) -> None:
        self.auth_service = auth_service
        self.email_service = email_service
        self.google_config = google_config or GoogleAuthConfig()
        self.google_fetch_fn = google_fetch_fn
        self._challenges: dict[str, EmailOtpChallenge] = {}

    def request_otp(
        self,
        email: str,
        full_name: str = "",
        accept_risk_disclosure: bool = False,
    ) -> EmailOtpChallenge:
        normalized = email.strip().lower()
        if not _EMAIL_RE.match(normalized):
            raise RegistrationError("Please enter a valid Gmail address.")

        existing = self.auth_service.get_user_by_email(normalized)
        mode = "login" if existing is not None else "register"

        cleaned_name = full_name.strip()
        if mode == "register":
            if len(cleaned_name) < 2:
                raise RegistrationError("Please enter your full legal name (at least 2 characters) to register with Gmail.")
            if not accept_risk_disclosure:
                raise RegistrationError("You must accept the Forex trading risk disclosure to register.")
        else:
            cleaned_name = existing.full_name

        code = f"{secrets.randbelow(900000) + 100000:06d}"
        salt = secrets.token_hex(12)
        challenge = EmailOtpChallenge(
            challenge_id=f"otp-{uuid.uuid4().hex[:12]}",
            email=normalized,
            mode=mode,
            full_name=cleaned_name,
            accept_risk_disclosure=accept_risk_disclosure or (mode == "login"),
            code_hash=_hash_otp(code, salt),
            salt=salt,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=self.OTP_TTL_MINUTES),
        )

        # Deliver code via Gmail SMTP before storing active challenge
        self.email_service.send_gmail_otp(normalized, code, mode=mode, full_name=cleaned_name)
        self._challenges[challenge.challenge_id] = challenge
        return challenge

    def verify_otp(
        self,
        challenge_id: str,
        code: str,
    ) -> tuple[Any, WalletAccount | None, str, bool]:
        challenge = self._challenges.get(challenge_id.strip())
        if challenge is None:
            raise AuthenticationError("Verification challenge not found. Please request a new Gmail code.")
        if challenge.consumed:
            raise AuthenticationError("This verification code has already been used. Please request a new one.")
        if datetime.now(timezone.utc) >= challenge.expires_at:
            raise AuthenticationError("Verification code expired. Please request a new Gmail code.")
        if challenge.attempts >= challenge.max_attempts:
            raise AuthenticationError("Too many incorrect attempts. Please request a new Gmail code.")

        challenge.attempts += 1
        candidate = _hash_otp(code, challenge.salt)
        if not hmac.compare_digest(candidate, challenge.code_hash):
            remaining = max(0, challenge.max_attempts - challenge.attempts)
            raise AuthenticationError(f"Invalid Gmail verification code ({remaining} attempt(s) remaining).")

        challenge.consumed = True
        return self.auth_service.register_or_login_gmail(
            email=challenge.email,
            full_name=challenge.full_name,
            auth_provider="gmail_smtp",
            accept_risk_disclosure=challenge.accept_risk_disclosure,
        )

    def authenticate_google_id_token(
        self,
        id_token: str,
        accept_risk_disclosure: bool = True,
    ) -> tuple[Any, WalletAccount | None, str, bool]:
        if not self.google_config.is_configured:
            raise AuthenticationError("Google Sign-In is not configured. Set GOOGLE_CLIENT_ID in .env.")
        cleaned = id_token.strip()
        if not cleaned:
            raise AuthenticationError("Google ID token is required.")

        url = f"https://oauth2.googleapis.com/tokeninfo?id_token={quote(cleaned, safe='')}"
        try:
            raw = self.google_fetch_fn(url, 8)
            info = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise AuthenticationError(f"Failed to verify Google ID token: {exc}") from exc

        if str(info.get("aud") or "") != self.google_config.client_id:
            raise AuthenticationError("Google ID token audience mismatch.")
        email_verified = str(info.get("email_verified") or "").lower() == "true"
        if not email_verified:
            raise AuthenticationError("Google account email is not verified.")

        email = str(info.get("email") or "").strip().lower()
        name = str(info.get("name") or "").strip()
        return self.auth_service.register_or_login_gmail(
            email=email,
            full_name=name,
            auth_provider="google_oauth",
            accept_risk_disclosure=accept_risk_disclosure,
        )

    def public_status(self) -> dict[str, Any]:
        return {
            "smtp": self.email_service.public_status(),
            "google_oauth_configured": self.google_config.is_configured,
            "google_client_id": self.google_config.client_id if self.google_config.is_configured else "",
        }
