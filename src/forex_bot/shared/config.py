from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"


def load_dotenv(env_path: str | Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """Lightweight stdlib .env loader that populates os.environ without overriding existing env vars."""
    path = Path(env_path)
    loaded: dict[str, str] = {}
    if not path.exists():
        return loaded
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            loaded[key] = value
            if key not in os.environ:
                os.environ[key] = value
    return loaded


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class PaystackConfig:
    environment: str = "test"
    transfers_enabled: bool = False
    public_key: str = ""
    secret_key: str = ""
    currency: str = "NGN"
    ngn_per_usd: Decimal = Decimal("1600")

    @property
    def is_configured(self) -> bool:
        return bool(self.public_key and self.secret_key)

    @property
    def is_live(self) -> bool:
        return self.environment.lower() == "live"


@dataclass
class SmtpConfig:
    host: str = "smtp.gmail.com"
    port: int = 587
    use_tls: bool = True
    username: str = ""
    password: str = ""
    from_name: str = "Forex Bot Platform"
    from_email: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.host and self.username and self.password)

    @property
    def effective_from_email(self) -> str:
        return self.from_email or self.username


@dataclass
class GoogleAuthConfig:
    client_id: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id)


@dataclass
class OandaConfig:
    environment: str = "live"  # live | practice
    api_token: str = ""
    account_id: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.api_token)

    @property
    def is_live(self) -> bool:
        return self.environment.lower() == "live"

    @property
    def base_url(self) -> str:
        return "https://api-fxtrade.oanda.com/v3" if self.is_live else "https://api-fxpractice.oanda.com/v3"


@dataclass
class PlatformSettings:
    paystack: PaystackConfig
    smtp: SmtpConfig
    google_auth: GoogleAuthConfig
    oanda: OandaConfig = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.oanda is None:
            self.oanda = OandaConfig()

    @classmethod
    def from_env(cls, env_path: str | Path | None = DEFAULT_ENV_PATH) -> PlatformSettings:
        if env_path is not None:
            load_dotenv(env_path)

        ngn_rate_raw = os.environ.get("PAYSTACK_NGN_PER_USD", "1600").strip() or "1600"
        try:
            ngn_rate = max(Decimal("1"), Decimal(ngn_rate_raw))
        except Exception:
            ngn_rate = Decimal("1600")

        paystack = PaystackConfig(
            environment=(os.environ.get("PAYSTACK_ENVIRONMENT", "test") or "test").strip().lower(),
            transfers_enabled=_parse_bool(os.environ.get("PAYSTACK_TRANSFERS_ENABLED"), default=False),
            public_key=os.environ.get("PAYSTACK_PUBLIC_KEY", "").strip(),
            secret_key=os.environ.get("PAYSTACK_SECRET_KEY", "").strip(),
            currency=(os.environ.get("PAYSTACK_CURRENCY", "NGN") or "NGN").strip().upper(),
            ngn_per_usd=ngn_rate,
        )

        port_raw = os.environ.get("SMTP_PORT", "587").strip() or "587"
        try:
            smtp_port = int(port_raw)
        except ValueError:
            smtp_port = 587

        smtp = SmtpConfig(
            host=(os.environ.get("SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com").strip(),
            port=smtp_port,
            use_tls=_parse_bool(os.environ.get("SMTP_USE_TLS"), default=True),
            username=os.environ.get("SMTP_USERNAME", "").strip(),
            password=os.environ.get("SMTP_PASSWORD", "").strip(),
            from_name=(os.environ.get("SMTP_FROM_NAME", "Forex Bot Platform") or "Forex Bot Platform").strip(),
            from_email=os.environ.get("SMTP_FROM_EMAIL", "").strip(),
        )

        google_auth = GoogleAuthConfig(
            client_id=os.environ.get("GOOGLE_CLIENT_ID", "").strip(),
        )

        oanda = OandaConfig(
            environment=(os.environ.get("OANDA_ENVIRONMENT", "live") or "live").strip().lower(),
            api_token=os.environ.get("OANDA_API_TOKEN", "").strip(),
            account_id=os.environ.get("OANDA_ACCOUNT_ID", "").strip(),
        )

        return cls(paystack=paystack, smtp=smtp, google_auth=google_auth, oanda=oanda)
