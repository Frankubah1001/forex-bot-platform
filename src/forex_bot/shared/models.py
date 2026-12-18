from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any


# Approved major currencies (8 majors forming the "Big 7" USD pairs + 21 crosses).
# Less transparent / restricted currencies (e.g. CNY) are intentionally excluded.
ALLOWED_MAJOR_CURRENCIES: frozenset[str] = frozenset(
    {"GBP", "AUD", "EUR", "USD", "CAD", "JPY", "CHF", "NZD"}
)

BIG_7_USD_PAIRS: tuple[str, ...] = (
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "USD/CHF",
    "AUD/USD",
    "USD/CAD",
    "NZD/USD",
)


class KycStatus(str, Enum):
    UNVERIFIED = "UNVERIFIED"
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class KycDocumentType(str, Enum):
    PASSPORT = "PASSPORT"
    NATIONAL_ID = "NATIONAL_ID"
    DRIVERS_LICENSE = "DRIVERS_LICENSE"


class BotState(str, Enum):
    IDLE = "IDLE"
    ACTIVE = "ACTIVE"
    PAUSED_GRACEFUL = "PAUSED_GRACEFUL"
    PAUSED_NEWS = "PAUSED_NEWS"
    PAUSED_SESSION = "PAUSED_SESSION"
    STOPPED_RISK_LIMIT = "STOPPED_RISK_LIMIT"
    EMERGENCY_CLOSING = "EMERGENCY_CLOSING"
    ERROR_DISCONNECTED = "ERROR_DISCONNECTED"


class LotTier(str, Enum):
    MICRO = "MICRO"        # 0.01 standard lots (~$0.10/pip)
    MINI = "MINI"          # 0.10 standard lots (~$1.00/pip)
    STANDARD = "STANDARD"  # 1.00 standard lots (~$10.00/pip)

    @property
    def base_lot_size(self) -> float:
        return {
            LotTier.MICRO: 0.01,
            LotTier.MINI: 0.10,
            LotTier.STANDARD: 1.00,
        }[self]

    @property
    def max_lot_size(self) -> float:
        return {
            LotTier.MICRO: 0.09,
            LotTier.MINI: 0.99,
            LotTier.STANDARD: 10.00,
        }[self]


class TrendState(str, Enum):
    UPTREND = "UPTREND"
    DOWNTREND = "DOWNTREND"
    SIDEWAYS = "SIDEWAYS"


class TradeSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class TradeStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class EventImpact(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class SentimentMode(str, Enum):
    FOLLOW_MAJORITY = "FOLLOW_MAJORITY"
    CONTRARIAN = "CONTRARIAN"


class LedgerEntryType(str, Enum):
    DEPOSIT = "DEPOSIT"
    WITHDRAWAL_REQUEST = "WITHDRAWAL_REQUEST"
    WITHDRAWAL_SETTLED = "WITHDRAWAL_SETTLED"
    BOT_ALLOCATE = "BOT_ALLOCATE"
    BOT_DEALLOCATE = "BOT_DEALLOCATE"
    MARGIN_LOCK = "MARGIN_LOCK"
    MARGIN_RELEASE = "MARGIN_RELEASE"
    REALIZED_PNL = "REALIZED_PNL"
    FEE = "FEE"


class DecisionType(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD_NEUTRAL = "HOLD_NEUTRAL"
    SKIP_NO_SIGNAL = "SKIP_NO_SIGNAL"
    BLOCKED_STATE = "BLOCKED_STATE"
    BLOCKED_DRAWDOWN = "BLOCKED_DRAWDOWN"
    BLOCKED_SESSION = "BLOCKED_SESSION"
    BLOCKED_NEWS = "BLOCKED_NEWS"
    BLOCKED_SPREAD = "BLOCKED_SPREAD"
    BLOCKED_MARGIN = "BLOCKED_MARGIN"
    BLOCKED_MAX_POSITIONS = "BLOCKED_MAX_POSITIONS"


def split_pair(symbol: str) -> tuple[str, str]:
    cleaned = symbol.strip().upper().replace("_", "/")
    if "/" not in cleaned or len(cleaned) != 7:
        raise ValueError(f"Invalid currency pair format '{symbol}'. Expected 'BASE/QUOTE' (e.g. 'EUR/USD').")
    base, quote = cleaned.split("/")
    return base, quote


def validate_currency_pair(symbol: str) -> str:
    base, quote = split_pair(symbol)
    if base == quote:
        raise ValueError(f"Base and quote currencies cannot match: {symbol}")
    if base not in ALLOWED_MAJOR_CURRENCIES or quote not in ALLOWED_MAJOR_CURRENCIES:
        raise ValueError(
            f"Unsupported currency pair '{symbol}'. Allowed currencies: {sorted(ALLOWED_MAJOR_CURRENCIES)}"
        )
    return f"{base}/{quote}"


def pip_size(symbol: str) -> float:
    _, quote = split_pair(symbol)
    return 0.01 if quote == "JPY" else 0.0001


def pip_value_usd_per_lot(symbol: str, price: float | None = None) -> float:
    """Approximate USD pip value for 1.00 standard lot (100,000 units)."""
    _, quote = split_pair(symbol)
    if quote == "USD":
        return 10.0
    if quote == "JPY":
        # 100,000 * 0.01 JPY = 1,000 JPY per pip; convert using USD/JPY ~ price
        ref_price = price if (price and price > 0) else 150.0
        return round(1000.0 / ref_price, 4)
    return 10.0


@dataclass(frozen=True)
class Candle:
    symbol: str
    timeframe: str
    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class PriceTick:
    symbol: str
    bid: float
    ask: float
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_pips(self) -> float:
        return round((self.ask - self.bid) / pip_size(self.symbol), 3)


@dataclass(frozen=True)
class EconomicEvent:
    event_id: str
    currency: str
    title: str
    impact: EventImpact
    scheduled_at_utc: datetime


@dataclass(frozen=True)
class SentimentSnapshot:
    symbol: str
    long_pct: float        # 0..100
    short_pct: float       # 0..100
    news_polarity: float = 0.0  # -1.0 (bearish shock) .. +1.0 (bullish shock)
    source: str = "aggregated"
    captured_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class BotConfig:
    bot_id: str
    user_id: str
    wallet_id: str
    magic_number: int
    allocated_capital: Decimal
    target_pairs: list[str]
    lot_tier: LotTier = LotTier.MICRO
    risk_per_trade_pct: float = 0.01          # 1% default
    max_daily_drawdown_pct: float = 0.05      # 5% kill-switch
    sl_pips: float = 25.0
    tp_pips: float = 50.0
    breakeven_trigger_pips: float = 15.0
    trailing_stop_pips: float = 15.0
    max_spread_pips: float = 2.5
    news_blackout_minutes: int = 30
    session_start_utc: int = 7                # London open
    session_end_utc: int = 20                 # NY late session
    leverage: float = 30.0
    max_open_positions_per_pair: int = 1
    sentiment_mode: SentimentMode = SentimentMode.FOLLOW_MAJORITY
    sentiment_threshold_pct: float = 65.0
    adx_trend_threshold: float = 25.0
    adx_neutral_threshold: float = 20.0
    close_positions_on_drawdown: bool = True

    def __post_init__(self) -> None:
        self.target_pairs = [validate_currency_pair(p) for p in self.target_pairs]
        if not self.target_pairs:
            raise ValueError("At least one valid target currency pair is required.")
        if not (0.001 <= self.risk_per_trade_pct <= 0.05):
            raise ValueError("risk_per_trade_pct must be between 0.1% and 5%.")
        if not (0.01 <= self.max_daily_drawdown_pct <= 0.25):
            raise ValueError("max_daily_drawdown_pct must be between 1% and 25%.")


@dataclass
class TradePosition:
    trade_id: str
    bot_id: str
    magic_number: int
    idempotency_key: str
    symbol: str
    side: TradeSide
    lot_size: float
    entry_price: float
    stop_loss: float
    take_profit: float
    margin_locked: Decimal
    broker_order_id: str
    status: TradeStatus = TradeStatus.OPEN
    breakeven_applied: bool = False
    spread_pips_at_entry: float = 0.0
    exit_price: float | None = None
    realized_pnl: Decimal = Decimal("0")
    close_reason: str | None = None
    opened_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    closed_at: datetime | None = None


@dataclass(frozen=True)
class LedgerEntry:
    entry_id: str
    wallet_id: str
    entry_type: LedgerEntryType
    amount: Decimal
    balance_after: Decimal
    reference_id: str
    idempotency_key: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DecisionAuditRecord:
    bot_id: str
    symbol: str
    bot_state: BotState
    decision: DecisionType
    reason: str
    indicators_snapshot: dict[str, Any]
    trade_id: str | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class KycSubmission:
    document_type: KycDocumentType
    document_number: str
    country: str
    date_of_birth: str  # YYYY-MM-DD
    residential_address: str
    submitted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    verified_at: datetime | None = None
    reviewer_notes: str = ""


@dataclass
class UserAccount:
    user_id: str
    email: str
    full_name: str
    password_hash: str
    password_salt: str
    wallet_id: str
    kyc_status: KycStatus = KycStatus.UNVERIFIED
    kyc_submission: KycSubmission | None = None
    risk_disclosure_accepted_at: datetime | None = None
    email_verified: bool = False
    auth_provider: str = "password"  # password | gmail_smtp | google_oauth
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class BotPromptRecord:
    prompt_id: str
    user_id: str
    bot_id: str
    prompt_text: str
    action: str
    summary: str
    allocated_delta: Decimal = Decimal("0")
    applied_changes: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
