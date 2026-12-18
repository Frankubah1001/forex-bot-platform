from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from forex_bot.analysis.currency_strength import CurrencyStrengthMeter
from forex_bot.analysis.technicals import analyze_technicals
from forex_bot.core.engine import TradingEngine
from forex_bot.core.prompt_parser import BotPromptInterpreter, DEFAULT_SUPPORTED_PAIRS
from forex_bot.execution.base_broker import BrokerAdapter, BrokerError
from forex_bot.execution.oanda_adapter import OandaBrokerAdapter, OandaExchangeRatesClient
from forex_bot.execution.paper_adapter import PaperBrokerAdapter
from forex_bot.ingestion.live_hub import LiveDataHub
from forex_bot.payments.paystack import (
    PaystackClient,
    PaystackError,
    PaystackTransferDisabledError,
)
from forex_bot.shared.config import PlatformSettings
from forex_bot.shared.models import (
    BotConfig,
    BotPromptRecord,
    BotState,
    Candle,
    EconomicEvent,
    EventImpact,
    KycStatus,
    LotTier,
    PriceTick,
    SentimentMode,
    SentimentSnapshot,
    TradeStatus,
    UserAccount,
    pip_size,
    validate_currency_pair,
)
from forex_bot.users.email_auth import (
    GmailAuthService,
    SmtpDeliveryError,
    SmtpEmailService,
    SmtpNotConfiguredError,
)
from forex_bot.users.service import (
    AuthenticationError,
    KycRequiredError,
    RegistrationError,
    UserAuthKycService,
)
from forex_bot.users.store import PlatformStateStore
from forex_bot.wallet.ledger import InsufficientFundsError, WalletLedgerService
from forex_bot.web.schema_inspector import inspect_sqlite_schema, parse_postgres_migrations

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_DB_PATH = Path(__file__).resolve().parents[3] / "data" / "platform.db"
SESSION_COOKIE_NAME = "fbp_session"


class MultiUserTradingRuntime:
    """Thread-safe multi-user runtime with registration, KYC, wallet ledger, bot prompting, and live paper broker."""

    def __init__(
        self,
        db_path: str | Path | None = DEFAULT_DB_PATH,
        live_data_hub: LiveDataHub | None = None,
        settings: PlatformSettings | None = None,
        paystack_client: PaystackClient | None = None,
        email_service: SmtpEmailService | None = None,
        gmail_auth_service: GmailAuthService | None = None,
        broker: BrokerAdapter | None = None,
        oanda_broker: OandaBrokerAdapter | None = None,
        oanda_rates_client: OandaExchangeRatesClient | None = None,
    ) -> None:
        self.lock = threading.RLock()
        self.settings = settings or PlatformSettings.from_env()
        self.wallet_service = WalletLedgerService()
        self.auth_service = UserAuthKycService(self.wallet_service)
        self.paystack = paystack_client or PaystackClient(self.settings.paystack)
        self.email_service = email_service or SmtpEmailService(self.settings.smtp)
        self.gmail_auth = gmail_auth_service or GmailAuthService(
            auth_service=self.auth_service,
            email_service=self.email_service,
            google_config=self.settings.google_auth,
        )
        self.oanda_v20 = oanda_broker or OandaBrokerAdapter(
            api_token=self.settings.oanda.api_token,
            account_id=self.settings.oanda.account_id,
            practice=not self.settings.oanda.is_live,
        )
        self.oanda_rates = oanda_rates_client or OandaExchangeRatesClient(
            api_key=self.settings.oanda.api_token,
        )
        self._custom_broker_injected = broker is not None
        self.broker: BrokerAdapter = broker or PaperBrokerAdapter()
        self.pairs = list(DEFAULT_SUPPORTED_PAIRS)
        self.prompt_interpreter = BotPromptInterpreter(tuple(self.pairs))
        self.store = PlatformStateStore(db_path) if db_path is not None else None
        self.live_hub = live_data_hub or LiveDataHub(
            conn=self.store._conn if self.store is not None else None,
            tracked_pairs=tuple(self.pairs),
        )
        self._paystack_tx_cache: dict[str, dict[str, Any]] = {}

        self.engines_by_user: dict[str, TradingEngine] = {}
        self.prompts_by_user: dict[str, list[BotPromptRecord]] = {}
        self._next_magic_number = 770100

        # Strictly live API market state — zero hardcoded prices, candles, or fake sentiment
        self.step_counter = 0
        self.candles_by_pair: dict[str, list[Candle]] = {}
        self.ticks: dict[str, PriceTick] = {}
        self.sentiments: dict[str, SentimentSnapshot] = {}
        self.market_data_source: str = "DISCONNECTED"
        self.market_data_last_sync: datetime | None = None
        self.market_data_error: str = ""
        self.market_sync_ttl_seconds: int = 300
        self.execution_notice: str = ""

        # Restore persisted users, wallets, bot configs, and prompt logs
        if self.store is not None:
            saved_bots, saved_prompts = self.store.load_all(self.wallet_service, self.auth_service)
            self.prompts_by_user = saved_prompts
            for user in self.auth_service.list_users():
                saved = saved_bots.get(user.user_id)
                if saved is not None:
                    cfg, desired_active = saved
                    self._next_magic_number = max(self._next_magic_number, cfg.magic_number + 1)
                else:
                    cfg = self._default_bot_config(user)
                    desired_active = False
                engine = TradingEngine(
                    config=cfg,
                    broker=self.broker,
                    wallet_service=self.wallet_service,
                )
                wallet = self.wallet_service.get_wallet(user.wallet_id)
                cfg.allocated_capital = wallet.allocated_capital
                engine.drawdown_guard.starting_day_capital = wallet.allocated_capital
                if desired_active and user.kyc_status == KycStatus.VERIFIED and wallet.allocated_capital > 0:
                    engine.start()
                self.engines_by_user[user.user_id] = engine

    def close(self) -> None:
        if self.store is not None:
            self.store.close()

    def _default_bot_config(self, user: UserAccount) -> BotConfig:
        magic = self._next_magic_number
        self._next_magic_number += 1
        return BotConfig(
            bot_id=f"bot-{user.user_id[-8:]}",
            user_id=user.user_id,
            wallet_id=user.wallet_id,
            magic_number=magic,
            allocated_capital=Decimal("0.00"),
            target_pairs=["EUR/USD", "GBP/USD", "USD/JPY", "GBP/JPY"],
            lot_tier=LotTier.MICRO,
            risk_per_trade_pct=0.015,
            max_daily_drawdown_pct=0.05,
            sl_pips=25.0,
            tp_pips=50.0,
            breakeven_trigger_pips=15.0,
            trailing_stop_pips=15.0,
            max_spread_pips=2.5,
            news_blackout_minutes=30,
            session_start_utc=0,
            session_end_utc=23,
            sentiment_mode=SentimentMode.FOLLOW_MAJORITY,
        )

    def _ensure_engine(self, user: UserAccount) -> TradingEngine:
        engine = self.engines_by_user.get(user.user_id)
        if engine is None:
            cfg = self._default_bot_config(user)
            engine = TradingEngine(
                config=cfg,
                broker=self.broker,
                wallet_service=self.wallet_service,
            )
            self.engines_by_user[user.user_id] = engine
            self._persist_bot(engine)
        return engine

    def _persist_user(self, user: UserAccount) -> None:
        if self.store is not None:
            self.store.save_user(user)

    def _persist_sessions(self) -> None:
        if self.store is not None:
            self.store.save_sessions(self.auth_service)

    def _persist_wallet(self, wallet_id: str) -> None:
        if self.store is not None:
            self.store.save_wallet(self.wallet_service.get_wallet(wallet_id))

    def _persist_bot(self, engine: TradingEngine) -> None:
        if self.store is not None:
            desired_active = engine.state in {
                BotState.ACTIVE,
                BotState.PAUSED_NEWS,
                BotState.PAUSED_SESSION,
            }
            self.store.save_bot_config(engine.config, desired_active)

    def _persist_prompt(self, record: BotPromptRecord) -> None:
        if self.store is not None:
            self.store.save_prompt(record)

    def _active_events(self, now: datetime) -> list[EconomicEvent]:
        if not self.live_hub.live_mode_enabled:
            return []
        return self.live_hub.get_upcoming_events(
            now - timedelta(hours=2),
            now + timedelta(hours=2),
        )

    def _current_sentiments(self, now: datetime) -> dict[str, SentimentSnapshot]:
        if self.sentiments:
            return self.live_hub.enrich_sentiments(self.sentiments, now_utc=now)
        # No hardcoded retail sentiment: derive purely from live RSS / Alpha Vantage / Finnhub headlines
        result: dict[str, SentimentSnapshot] = {}
        for sym in self.pairs:
            live_sent = self.live_hub.get_sentiment(sym)
            if live_sent is not None:
                result[sym] = live_sent
        return result

    def poll_live_feeds(self, force: bool = False) -> dict[str, Any]:
        return self.live_hub.poll_due_feeds(force=force)

    def configure_oanda(
        self,
        api_token: str | None = None,
        account_id: str | None = None,
        environment: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if api_token is not None and api_token.strip():
                tok = api_token.strip()
                self.settings.oanda.api_token = tok
                self.oanda_v20.api_token = tok
                self.oanda_rates.api_key = tok
            if account_id is not None:
                acc = account_id.strip()
                self.settings.oanda.account_id = acc
                self.oanda_v20.account_id = acc
            if environment is not None and environment.strip().lower() in {"live", "practice"}:
                env = environment.strip().lower()
                self.settings.oanda.environment = env
                self.oanda_v20.practice = env != "live"
                self.oanda_v20.base_url = self.settings.oanda.base_url
            self.market_data_last_sync = None
        self.sync_live_market_data(force=True)
        return self.get_broker_status()

    def sync_live_market_data(self, force: bool = False) -> dict[str, Any]:
        """Fetches real-time quotes, OHLC candles, and Position Book data strictly from OANDA APIs.

        Never fabricates hardcoded prices or random-walk candles if the API is unavailable.
        """
        now = datetime.now(timezone.utc)
        with self.lock:
            if not force and self.market_data_last_sync is not None:
                elapsed = (now - self.market_data_last_sync).total_seconds()
                if elapsed < self.market_sync_ttl_seconds and self.ticks:
                    return {"synced": False, "cached": True, "source": self.market_data_source}
            has_key = bool(self.oanda_v20.api_token or self.oanda_rates.api_key)

        if not has_key:
            with self.lock:
                self.market_data_source = "DISCONNECTED"
                self.market_data_error = "OANDA_API_TOKEN is not configured. Add your OANDA key in .env."
            return {"synced": False, "error": self.market_data_error}

        # 1. Try OANDA v20 Trading & Streaming API first (gives real broker execution + H1 candles + Position Book)
        v20_err = ""
        if self.oanda_v20.api_token:
            try:
                if self.oanda_v20.health_check():
                    ticks = self.oanda_v20.get_latest_ticks(self.pairs)
                    candles_map: dict[str, list[Candle]] = {}
                    sentiments_map: dict[str, SentimentSnapshot] = {}
                    for sym in self.pairs:
                        c = self.oanda_v20.get_candles(sym, timeframe="H1", count=80)
                        if c:
                            candles_map[sym] = c
                        s = self.oanda_v20.get_sentiment(sym)
                        if s is not None:
                            sentiments_map[sym] = s
                    with self.lock:
                        if not self._custom_broker_injected:
                            self.broker = self.oanda_v20
                            for eng in self.engines_by_user.values():
                                eng.broker = self.oanda_v20
                        self.ticks = ticks
                        self.candles_by_pair = candles_map
                        self.sentiments = sentiments_map
                        self.market_data_source = f"OANDA v20 ({self.oanda_v20.environment.upper()})"
                        self.market_data_last_sync = now
                        self.market_data_error = ""
                        self.market_sync_ttl_seconds = 15
                        self.execution_notice = (
                            f"Live OANDA v20 {self.oanda_v20.environment.upper()} broker execution active "
                            f"(Account {self.oanda_v20.account_id})."
                        )
                    return {"synced": True, "source": self.market_data_source, "pairs": len(ticks)}
                v20_err = self.oanda_v20.last_error
            except BrokerError as exc:
                v20_err = str(exc)

        # 2. Fallback to OANDA Exchange Rates API v2 (for Exchange Rates API keys)
        if self.oanda_rates.api_key:
            try:
                candles_map, ticks_map = self.oanda_rates.fetch_all_pairs(self.pairs, count=65)
                if ticks_map and candles_map:
                    with self.lock:
                        self.ticks = ticks_map
                        self.candles_by_pair = candles_map
                        self.sentiments = {}  # No fake retail percentages; live RSS/JSON news only
                        self.market_data_source = "OANDA Exchange Rates API v2"
                        self.market_data_last_sync = now
                        self.market_data_error = ""
                        self.market_sync_ttl_seconds = 300
                        self.execution_notice = (
                            "Real OANDA quotes & candles active via OANDA Exchange Rates API v2. "
                            "Order execution is in Paper Mode because this key is an Exchange Rates key "
                            "(OANDA v20 Trading API returned: "
                            f"{v20_err or 'requires v20 Personal Access Token'})."
                        )
                    return {"synced": True, "source": self.market_data_source, "pairs": len(ticks_map)}
            except BrokerError as exc:
                with self.lock:
                    self.market_data_source = "DISCONNECTED"
                    self.market_data_error = f"OANDA v20: {v20_err} | Exchange Rates API: {exc}"
                return {"synced": False, "error": self.market_data_error}

        with self.lock:
            self.market_data_source = "DISCONNECTED"
            self.market_data_error = v20_err or "Failed to connect to OANDA API."
        return {"synced": False, "error": self.market_data_error}

    def get_broker_status(self) -> dict[str, Any]:
        with self.lock:
            if isinstance(self.broker, OandaBrokerAdapter) and self.oanda_v20.connected:
                exec_mode = f"OANDA_V20_{self.oanda_v20.environment.upper()}"
            elif self.oanda_rates.connected:
                exec_mode = "PAPER_DATA_FROM_OANDA_EXCHANGE_RATES"
            else:
                exec_mode = "DISCONNECTED"
            return {
                "market_data_source": self.market_data_source,
                "market_data_connected": bool(self.ticks),
                "market_data_last_sync": (
                    self.market_data_last_sync.isoformat() if self.market_data_last_sync else None
                ),
                "market_data_error": self.market_data_error,
                "execution_mode": exec_mode,
                "execution_notice": self.execution_notice,
                "oanda_v20": self.oanda_v20.public_status(),
                "oanda_rates": self.oanda_rates.public_status(),
            }

    # ------------------------------------------------------------------
    # Auth & KYC Operations
    # ------------------------------------------------------------------
    def register_user(
        self,
        email: str,
        full_name: str,
        password: str,
        accept_risk_disclosure: bool,
    ) -> tuple[UserAccount, str]:
        with self.lock:
            user, wallet, token = self.auth_service.register(
                email=email,
                full_name=full_name,
                password=password,
                accept_risk_disclosure=accept_risk_disclosure,
            )
            engine = self._ensure_engine(user)
            self._persist_user(user)
            self._persist_wallet(wallet.wallet_id)
            self._persist_bot(engine)
            self._persist_sessions()
            return user, token

    def login_user(self, email: str, password: str) -> tuple[UserAccount, str]:
        with self.lock:
            user, token = self.auth_service.login(email=email, password=password)
            self._ensure_engine(user)
            self._persist_sessions()
            return user, token

    def logout_user(self, token: str | None) -> None:
        with self.lock:
            self.auth_service.logout(token)
            self._persist_sessions()

    def request_gmail_otp(
        self,
        email: str,
        full_name: str = "",
        accept_risk_disclosure: bool = False,
    ) -> dict[str, Any]:
        with self.lock:
            challenge = self.gmail_auth.request_otp(
                email=email,
                full_name=full_name,
                accept_risk_disclosure=accept_risk_disclosure,
            )
            return {
                "challenge_id": challenge.challenge_id,
                "email": challenge.email,
                "mode": challenge.mode,
                "expires_in_seconds": GmailAuthService.OTP_TTL_MINUTES * 60,
                "message": f"Verification code sent to {challenge.email} via Gmail SMTP.",
            }

    def verify_gmail_otp(self, challenge_id: str, code: str) -> tuple[UserAccount, str, bool]:
        with self.lock:
            user, created_wallet, token, is_new = self.gmail_auth.verify_otp(challenge_id, code)
            engine = self._ensure_engine(user)
            self._persist_user(user)
            if created_wallet is not None:
                self._persist_wallet(created_wallet.wallet_id)
            self._persist_bot(engine)
            self._persist_sessions()
            return user, token, is_new

    def authenticate_google_token(
        self,
        id_token: str,
        accept_risk_disclosure: bool = True,
    ) -> tuple[UserAccount, str, bool]:
        with self.lock:
            user, created_wallet, token, is_new = self.gmail_auth.authenticate_google_id_token(
                id_token=id_token,
                accept_risk_disclosure=accept_risk_disclosure,
            )
            engine = self._ensure_engine(user)
            self._persist_user(user)
            if created_wallet is not None:
                self._persist_wallet(created_wallet.wallet_id)
            self._persist_bot(engine)
            self._persist_sessions()
            return user, token, is_new

    def configure_smtp(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.email_service.configure(
                host=data.get("host"),
                port=data.get("port"),
                use_tls=data.get("use_tls"),
                username=data.get("username"),
                password=data.get("password"),
                from_name=data.get("from_name"),
                from_email=data.get("from_email"),
            )
            return self.email_service.public_status()

    def submit_kyc(
        self,
        user: UserAccount,
        document_type: str,
        document_number: str,
        country: str,
        date_of_birth: str,
        residential_address: str,
        auto_verify: bool = True,
    ) -> UserAccount:
        with self.lock:
            updated = self.auth_service.submit_kyc(
                user_id=user.user_id,
                document_type=document_type,
                document_number=document_number,
                country=country,
                date_of_birth=date_of_birth,
                residential_address=residential_address,
                auto_verify=auto_verify,
            )
            self._persist_user(updated)
            return updated

    # ------------------------------------------------------------------
    # Wallet Operations (KYC-Gated)
    # ------------------------------------------------------------------
    def deposit_wallet(self, user: UserAccount, amount: Decimal, method: str = "CARD") -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            method_clean = method.strip().upper() or "CARD"
            ref = f"{method_clean.lower()}-{uuid.uuid4().hex[:8]}"
            idem = str(uuid.uuid4())
            entry = self.wallet_service.deposit(user.wallet_id, amount, ref, idem)
            if entry is not None:
                entry.metadata["method"] = method_clean
            self._persist_wallet(user.wallet_id)
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            return {
                "reference_id": ref,
                "method": method_clean,
                "deposited": float(amount),
                "total_balance": float(wallet.total_balance),
                "available_for_withdrawal": float(wallet.available_for_withdrawal),
            }

    def withdraw_wallet(self, user: UserAccount, amount: Decimal, channel: str = "MANUAL") -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            if channel.strip().upper() == "PAYSTACK_TRANSFER":
                # Enforces PAYSTACK_TRANSFERS_ENABLED=false before touching funds
                self.paystack.initiate_transfer(amount, recipient_code="", reason="User wallet withdrawal")
            ref = f"wd-{uuid.uuid4().hex[:8]}"
            self.wallet_service.withdraw(user.wallet_id, amount, ref, str(uuid.uuid4()))
            self._persist_wallet(user.wallet_id)
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            return {
                "reference_id": ref,
                "withdrawn": float(amount),
                "total_balance": float(wallet.total_balance),
                "available_for_withdrawal": float(wallet.available_for_withdrawal),
            }

    def initialize_paystack_deposit(
        self,
        user: UserAccount,
        amount_usd: Decimal,
        currency: str | None = None,
        callback_url: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            init = self.paystack.initialize_transaction(
                email=user.email,
                amount_usd=amount_usd,
                currency=currency,
                callback_url=callback_url,
                metadata={"user_id": user.user_id, "wallet_id": user.wallet_id},
            )
            tx_info = {
                "reference": init.reference,
                "user_id": user.user_id,
                "wallet_id": user.wallet_id,
                "amount_usd": str(init.amount_usd),
                "charge_amount": str(init.charge_amount),
                "currency": init.currency,
                "status": "PENDING",
                "environment": init.environment,
            }
            self._paystack_tx_cache[init.reference] = tx_info
            if self.store is not None:
                self.store.save_paystack_tx(
                    reference=init.reference,
                    user_id=user.user_id,
                    wallet_id=user.wallet_id,
                    amount_usd=init.amount_usd,
                    charge_amount=init.charge_amount,
                    currency=init.currency,
                    status="PENDING",
                    environment=init.environment,
                )
            return {
                "reference": init.reference,
                "authorization_url": init.authorization_url,
                "access_code": init.access_code,
                "public_key": init.public_key,
                "amount_usd": float(init.amount_usd),
                "charge_amount": float(init.charge_amount),
                "amount_subunits": init.amount_subunits,
                "currency": init.currency,
                "environment": init.environment,
                "email": user.email,
            }

    def _credit_verified_paystack(
        self,
        user: UserAccount,
        reference: str,
        credited_usd: Decimal,
        paid_amount: Decimal,
        currency: str,
        channel: str,
        paid_at: str | None,
    ) -> dict[str, Any]:
        idem_key = f"paystack:{reference}"
        entry = self.wallet_service.deposit(user.wallet_id, credited_usd, reference, idem_key)
        if entry is not None:
            entry.metadata.update(
                {
                    "method": "PAYSTACK_LIVE" if self.paystack.config.is_live else "PAYSTACK_TEST",
                    "channel": channel,
                    "paid_amount": str(paid_amount),
                    "paid_currency": currency,
                }
            )
        self._persist_wallet(user.wallet_id)
        if self.store is not None:
            self.store.save_paystack_tx(
                reference=reference,
                user_id=user.user_id,
                wallet_id=user.wallet_id,
                amount_usd=credited_usd,
                charge_amount=paid_amount,
                currency=currency,
                status="VERIFIED",
                channel=channel,
                environment=self.paystack.config.environment,
                verified_at=paid_at or datetime.now(timezone.utc).isoformat(),
            )
        if entry is not None:
            self.email_service.send_deposit_receipt(user.email, user.full_name, credited_usd, reference)
        wallet = self.wallet_service.get_wallet(user.wallet_id)
        return {
            "reference": reference,
            "credited_usd": float(credited_usd),
            "paid_amount": float(paid_amount),
            "currency": currency,
            "channel": channel,
            "already_credited": entry is None,
            "total_balance": float(wallet.total_balance),
            "available_for_withdrawal": float(wallet.available_for_withdrawal),
        }

    def verify_paystack_deposit(self, user: UserAccount, reference: str) -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            tx_record = self._paystack_tx_cache.get(reference) or (
                self.store.get_paystack_tx(reference) if self.store is not None else None
            )
            if tx_record is not None and tx_record["user_id"] != user.user_id:
                raise PaystackError("This Paystack transaction reference does not belong to your account.")

            verified = self.paystack.verify_transaction(reference)
            if verified.status != "success":
                raise PaystackError(
                    f"Paystack transaction '{reference}' is not successful (status: {verified.status})."
                )
            if tx_record is None and verified.customer_email and verified.customer_email != user.email.lower():
                raise PaystackError("Paystack customer email does not match your registered account.")

            return self._credit_verified_paystack(
                user=user,
                reference=verified.reference,
                credited_usd=verified.credited_usd,
                paid_amount=verified.paid_amount,
                currency=verified.currency,
                channel=verified.channel,
                paid_at=verified.paid_at,
            )

    def handle_paystack_webhook(self, raw_body: bytes, signature: str) -> dict[str, Any]:
        if not self.paystack.verify_webhook_signature(raw_body, signature):
            raise AuthenticationError("Invalid Paystack webhook signature.")
        payload = json.loads(raw_body.decode("utf-8"))
        event_type = str(payload.get("event") or "")
        if event_type != "charge.success":
            return {"ok": True, "ignored_event": event_type}

        data = payload.get("data") or {}
        reference = str(data.get("reference") or "").strip()
        if not reference:
            raise PaystackError("Webhook payload missing transaction reference.")

        with self.lock:
            tx_record = self._paystack_tx_cache.get(reference) or (
                self.store.get_paystack_tx(reference) if self.store is not None else None
            )
            user: UserAccount | None = None
            if tx_record is not None:
                user = self.auth_service.get_user(tx_record["user_id"])
            else:
                meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
                if meta.get("user_id") and meta["user_id"] in self.auth_service._users_by_id:
                    user = self.auth_service.get_user(meta["user_id"])
                else:
                    cust_email = str((data.get("customer") or {}).get("email") or "").strip().lower()
                    user = self.auth_service.get_user_by_email(cust_email) if cust_email else None

            if user is None:
                return {"ok": True, "ignored": "No matching user found for reference."}

            paid_subunits = int(data.get("amount") or 0)
            paid_major = (Decimal(paid_subunits) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            ccy = str(data.get("currency") or self.paystack.config.currency).upper()
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            if ccy == "USD":
                credited_usd = paid_major
            elif meta.get("amount_usd"):
                credited_usd = Decimal(str(meta["amount_usd"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            else:
                credited_usd = (paid_major / self.paystack.config.ngn_per_usd).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )

            res = self._credit_verified_paystack(
                user=user,
                reference=reference,
                credited_usd=credited_usd,
                paid_amount=paid_major,
                currency=ccy,
                channel=str(data.get("channel") or "paystack_webhook"),
                paid_at=data.get("paid_at"),
            )
            return {"ok": True, **res}

    def allocate_to_bot(self, user: UserAccount, amount: Decimal) -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            self.wallet_service.allocate_to_bot(
                user.wallet_id, engine.config.bot_id, amount, f"alloc-{uuid.uuid4().hex[:10]}"
            )
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            engine.config.allocated_capital = wallet.allocated_capital
            engine.drawdown_guard.sync_capital(wallet.allocated_capital)
            self._persist_wallet(user.wallet_id)
            self._persist_bot(engine)
            return {
                "allocated_delta": float(amount),
                "allocated_capital": float(wallet.allocated_capital),
                "available_for_withdrawal": float(wallet.available_for_withdrawal),
            }

    def deallocate_from_bot(self, user: UserAccount, amount: Decimal | None = None) -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            release_amt = amount if amount is not None else wallet.free_margin_in_pool
            if release_amt <= 0:
                raise InsufficientFundsError("No free unencumbered bot capital available to release.")
            self.wallet_service.deallocate_from_bot(
                user.wallet_id, engine.config.bot_id, release_amt, f"dealloc-{uuid.uuid4().hex[:10]}"
            )
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            engine.config.allocated_capital = wallet.allocated_capital
            self._persist_wallet(user.wallet_id)
            self._persist_bot(engine)
            return {
                "released_amount": float(release_amt),
                "allocated_capital": float(wallet.allocated_capital),
                "available_for_withdrawal": float(wallet.available_for_withdrawal),
            }

    # ------------------------------------------------------------------
    # Bot Prompting & Direct Controls (KYC-Gated)
    # ------------------------------------------------------------------
    def prompt_bot(
        self,
        user: UserAccount,
        prompt_text: str,
        explicit_allocate_amount: Decimal | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            parsed = self.prompt_interpreter.parse(prompt_text)

            allocated_delta = Decimal("0")
            applied_changes: dict[str, Any] = {}
            summary_parts: list[str] = []

            if parsed.action == "EMERGENCY_STOP":
                closed = engine.emergency_stop(self.ticks)
                applied_changes["closed_positions"] = len(closed)
                summary_parts.append(f"Emergency stop executed; closed {len(closed)} open position(s).")
            elif parsed.action == "PAUSE":
                if engine.state in {BotState.ACTIVE, BotState.PAUSED_NEWS, BotState.PAUSED_SESSION}:
                    engine.graceful_pause()
                    summary_parts.append("Bot switched to PAUSED_GRACEFUL (monitoring open trades only).")
                else:
                    summary_parts.append(f"Bot is already {engine.state.value}.")
            elif parsed.action == "DEALLOCATE":
                res = self.deallocate_from_bot(user, parsed.deallocate_amount)
                released = Decimal(str(res["released_amount"]))
                allocated_delta = -released
                applied_changes["released_amount"] = float(released)
                summary_parts.append(f"Released ${released:.2f} back to withdrawable wallet balance.")
            else:
                # START_TRADING: compute wallet capital allocation first
                target_alloc = explicit_allocate_amount or parsed.allocate_amount
                if target_alloc is None and parsed.allocate_pct_of_wallet is not None:
                    raw = wallet.available_for_withdrawal * Decimal(str(parsed.allocate_pct_of_wallet))
                    target_alloc = raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

                if target_alloc is not None and target_alloc > 0:
                    self.wallet_service.allocate_to_bot(
                        user.wallet_id, engine.config.bot_id, target_alloc, f"prompt-alloc-{uuid.uuid4().hex[:10]}"
                    )
                    allocated_delta = target_alloc
                    applied_changes["allocated_from_wallet"] = float(target_alloc)
                    summary_parts.append(f"Allocated ${target_alloc:.2f} from wallet to bot pool.")
                elif wallet.allocated_capital <= 0:
                    if wallet.available_for_withdrawal > 0:
                        auto_alloc = wallet.available_for_withdrawal
                        self.wallet_service.allocate_to_bot(
                            user.wallet_id, engine.config.bot_id, auto_alloc, f"prompt-alloc-{uuid.uuid4().hex[:10]}"
                        )
                        allocated_delta = auto_alloc
                        applied_changes["allocated_from_wallet"] = float(auto_alloc)
                        summary_parts.append(
                            f"Allocated full available wallet balance (${auto_alloc:.2f}) to bot pool."
                        )
                    else:
                        raise InsufficientFundsError(
                            "Your wallet has $0.00 available. Please fund your wallet first before prompting the bot to trade."
                        )

                wallet = self.wallet_service.get_wallet(user.wallet_id)
                engine.config.allocated_capital = wallet.allocated_capital
                engine.drawdown_guard.sync_capital(wallet.allocated_capital)

                # Apply parsed strategy & guardrail overrides
                if parsed.target_pairs:
                    engine.config.target_pairs = list(parsed.target_pairs)
                    applied_changes["target_pairs"] = list(parsed.target_pairs)
                    summary_parts.append(f"Pairs: {', '.join(parsed.target_pairs)}.")
                if parsed.lot_tier is not None:
                    engine.config.lot_tier = parsed.lot_tier
                    applied_changes["lot_tier"] = parsed.lot_tier.value
                if parsed.risk_per_trade_pct is not None:
                    engine.config.risk_per_trade_pct = parsed.risk_per_trade_pct
                    applied_changes["risk_per_trade_pct"] = round(parsed.risk_per_trade_pct * 100, 2)
                if parsed.max_daily_drawdown_pct is not None:
                    engine.config.max_daily_drawdown_pct = parsed.max_daily_drawdown_pct
                    engine.drawdown_guard.max_daily_drawdown_pct = parsed.max_daily_drawdown_pct
                    applied_changes["max_daily_drawdown_pct"] = round(parsed.max_daily_drawdown_pct * 100, 2)
                if parsed.sl_pips is not None:
                    engine.config.sl_pips = parsed.sl_pips
                    applied_changes["sl_pips"] = parsed.sl_pips
                if parsed.tp_pips is not None:
                    engine.config.tp_pips = parsed.tp_pips
                    applied_changes["tp_pips"] = parsed.tp_pips
                if parsed.max_spread_pips is not None:
                    engine.config.max_spread_pips = parsed.max_spread_pips
                    applied_changes["max_spread_pips"] = parsed.max_spread_pips
                if parsed.sentiment_mode is not None:
                    engine.config.sentiment_mode = parsed.sentiment_mode
                    applied_changes["sentiment_mode"] = parsed.sentiment_mode.value
                if parsed.profile is not None:
                    applied_changes["profile"] = parsed.profile

                # Activate bot
                if engine.state == BotState.STOPPED_RISK_LIMIT:
                    engine.fsm.transition(BotState.IDLE, "Manual reset via user prompt.")
                    engine.drawdown_guard.daily_realized_pnl = Decimal("0")
                if engine.state == BotState.IDLE:
                    engine.start()
                elif engine.state == BotState.PAUSED_GRACEFUL:
                    engine.resume()

                # Evaluate immediately on current market data so user gets instant trading feedback
                now = datetime.now(timezone.utc)
                engine.step(
                    now_utc=now,
                    ticks=self.ticks,
                    candles_by_pair=self.candles_by_pair,
                    events=self._active_events(now),
                    sentiments=self._current_sentiments(now),
                )
                summary_parts.append(
                    f"Bot is {engine.state.value} trading with ${wallet.allocated_capital:.2f} pool capital."
                )

            record = BotPromptRecord(
                prompt_id=f"prm-{uuid.uuid4().hex[:10]}",
                user_id=user.user_id,
                bot_id=engine.config.bot_id,
                prompt_text=parsed.raw_prompt,
                action=parsed.action,
                summary=" ".join(summary_parts),
                allocated_delta=allocated_delta,
                applied_changes=applied_changes,
            )
            self.prompts_by_user.setdefault(user.user_id, []).append(record)
            self._persist_wallet(user.wallet_id)
            self._persist_bot(engine)
            self._persist_prompt(record)

            return {
                "ok": True,
                "state": engine.state.value,
                "summary": record.summary,
                "prompt": self._serialize_prompt(record),
            }

    def start_bot(self, user: UserAccount) -> str:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            if wallet.allocated_capital <= 0:
                if wallet.available_for_withdrawal > 0:
                    raise InsufficientFundsError(
                        "Allocate funds from your wallet to the bot pool (or use Prompt Bot to Trade) before starting."
                    )
                raise InsufficientFundsError(
                    "Fund your wallet and allocate capital to your bot before starting."
                )
            engine.config.allocated_capital = wallet.allocated_capital
            engine.drawdown_guard.sync_capital(wallet.allocated_capital)
            if engine.state == BotState.STOPPED_RISK_LIMIT:
                engine.fsm.transition(BotState.IDLE, "Manual reset after drawdown halt.")
                engine.drawdown_guard.daily_realized_pnl = Decimal("0")
            if engine.state == BotState.IDLE:
                engine.start()
            elif engine.state == BotState.PAUSED_GRACEFUL:
                engine.resume()
            now = datetime.now(timezone.utc)
            engine.step(
                now_utc=now,
                ticks=self.ticks,
                candles_by_pair=self.candles_by_pair,
                events=self._active_events(now),
                sentiments=self._current_sentiments(now),
            )
            self._persist_wallet(user.wallet_id)
            self._persist_bot(engine)
            return engine.state.value

    def pause_bot(self, user: UserAccount) -> str:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            if engine.state in {BotState.ACTIVE, BotState.PAUSED_NEWS, BotState.PAUSED_SESSION}:
                engine.graceful_pause()
            self._persist_bot(engine)
            return engine.state.value

    def emergency_stop_bot(self, user: UserAccount) -> tuple[str, int]:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            closed = engine.emergency_stop(self.ticks)
            self._persist_wallet(user.wallet_id)
            self._persist_bot(engine)
            return engine.state.value, len(closed)

    def update_bot_config(self, user: UserAccount, data: dict[str, Any]) -> None:
        with self.lock:
            self.auth_service.require_kyc_verified(user.user_id)
            engine = self._ensure_engine(user)
            cfg = engine.config
            if "target_pairs" in data and isinstance(data["target_pairs"], list):
                validated = [validate_currency_pair(p) for p in data["target_pairs"]]
                if not validated:
                    raise ValueError("Select at least one currency pair.")
                for p in validated:
                    if p not in self.pairs:
                        raise ValueError(f"Unsupported feed pair: {p}")
                cfg.target_pairs = validated
            if "lot_tier" in data:
                cfg.lot_tier = LotTier(data["lot_tier"])
            if "risk_per_trade_pct" in data:
                val = float(data["risk_per_trade_pct"]) / 100.0
                if not (0.001 <= val <= 0.05):
                    raise ValueError("Risk per trade must be between 0.1% and 5%.")
                cfg.risk_per_trade_pct = val
            if "max_daily_drawdown_pct" in data:
                val = float(data["max_daily_drawdown_pct"]) / 100.0
                if not (0.01 <= val <= 0.25):
                    raise ValueError("Max daily drawdown must be between 1% and 25%.")
                cfg.max_daily_drawdown_pct = val
                engine.drawdown_guard.max_daily_drawdown_pct = val
            if "sl_pips" in data:
                cfg.sl_pips = max(5.0, float(data["sl_pips"]))
            if "tp_pips" in data:
                cfg.tp_pips = max(5.0, float(data["tp_pips"]))
            if "max_spread_pips" in data:
                cfg.max_spread_pips = max(0.5, float(data["max_spread_pips"]))
            if "sentiment_mode" in data:
                cfg.sentiment_mode = SentimentMode(data["sentiment_mode"])
            self._persist_bot(engine)

    # ------------------------------------------------------------------
    # Live Market Sync & Multi-User Evaluation (Zero Hardcoded Figures)
    # ------------------------------------------------------------------
    def tick_once(self) -> None:
        with self.lock:
            if not self.ticks or not self.candles_by_pair:
                return
            self.step_counter += 1
            now = datetime.now(timezone.utc)
            events = self._active_events(now)
            live_sentiments = self._current_sentiments(now)
            for user_id, engine in list(self.engines_by_user.items()):
                if engine.state in {BotState.IDLE, BotState.STOPPED_RISK_LIMIT}:
                    continue
                user = self.auth_service.get_user(user_id)
                if user.kyc_status != KycStatus.VERIFIED:
                    continue
                wallet = self.wallet_service.get_wallet(user.wallet_id)
                before_len = len(wallet.ledger)
                engine.step(
                    now_utc=now,
                    ticks=self.ticks,
                    candles_by_pair=self.candles_by_pair,
                    events=events,
                    sentiments=live_sentiments,
                )
                if len(wallet.ledger) != before_len:
                    engine.config.allocated_capital = wallet.allocated_capital
                    self._persist_wallet(user.wallet_id)
                    self._persist_bot(engine)

    # ------------------------------------------------------------------
    # Snapshot Serialization
    # ------------------------------------------------------------------
    @staticmethod
    def _serialize_prompt(record: BotPromptRecord) -> dict[str, Any]:
        return {
            "prompt_id": record.prompt_id,
            "prompt_text": record.prompt_text,
            "action": record.action,
            "summary": record.summary,
            "allocated_delta": float(record.allocated_delta),
            "applied_changes": record.applied_changes,
            "created_at": record.created_at.isoformat(),
        }

    def get_snapshot(self, user: UserAccount) -> dict[str, Any]:
        with self.lock:
            now = datetime.now(timezone.utc)
            engine = self._ensure_engine(user)
            wallet = self.wallet_service.get_wallet(user.wallet_id)
            meter = CurrencyStrengthMeter(lookback_candles=12)
            strength_scores = meter.compute_scores(self.candles_by_pair)

            try:
                open_positions = self.broker.list_open_positions(engine.config.magic_number)
            except BrokerError:
                open_positions = []

            floating_total = Decimal("0")
            open_rows: list[dict[str, Any]] = []
            for p in open_positions:
                tick = self.ticks.get(p.symbol)
                fpnl = self.broker.compute_floating_pnl(p, tick) if tick is not None else Decimal("0")
                floating_total += fpnl
                open_rows.append(
                    {
                        "trade_id": p.trade_id,
                        "broker_order_id": p.broker_order_id,
                        "magic_number": p.magic_number,
                        "symbol": p.symbol,
                        "side": p.side.value,
                        "lot_size": p.lot_size,
                        "entry_price": p.entry_price,
                        "current_price": (tick.bid if p.side.value == "BUY" else tick.ask) if tick else p.entry_price,
                        "stop_loss": p.stop_loss,
                        "take_profit": p.take_profit,
                        "breakeven_applied": p.breakeven_applied,
                        "margin_locked": float(p.margin_locked),
                        "floating_pnl": float(fpnl),
                        "opened_at": p.opened_at.isoformat(),
                    }
                )

            if isinstance(self.broker, OandaBrokerAdapter):
                try:
                    closed_rows = self.broker.list_closed_trades(engine.config.magic_number, count=20)
                except BrokerError:
                    closed_rows = []
            elif isinstance(self.broker, PaperBrokerAdapter):
                closed_rows = [
                    {
                        "trade_id": p.trade_id,
                        "symbol": p.symbol,
                        "side": p.side.value,
                        "lot_size": p.lot_size,
                        "entry_price": p.entry_price,
                        "exit_price": p.exit_price,
                        "realized_pnl": float(p.realized_pnl),
                        "close_reason": p.close_reason,
                        "closed_at": p.closed_at.isoformat() if p.closed_at else None,
                    }
                    for p in reversed(list(self.broker._positions.values()))
                    if p.status == TradeStatus.CLOSED and p.magic_number == engine.config.magic_number
                ][:20]
            else:
                closed_rows = []

            live_sentiments = self._current_sentiments(now)
            market_rows: list[dict[str, Any]] = []
            for sym in self.pairs:
                tick = self.ticks.get(sym)
                candles = self.candles_by_pair.get(sym)
                if tick is None or not candles or len(candles) < 20:
                    continue
                tech = analyze_technicals(
                    candles,
                    adx_trend_threshold=engine.config.adx_trend_threshold,
                    adx_neutral_threshold=engine.config.adx_neutral_threshold,
                )
                sent = live_sentiments.get(sym)
                market_rows.append(
                    {
                        "symbol": sym,
                        "targeted": sym in engine.config.target_pairs,
                        "bid": tick.bid,
                        "ask": tick.ask,
                        "spread_pips": tick.spread_pips,
                        "trend_state": tech.trend_state.value,
                        "adx": tech.adx,
                        "rsi": tech.rsi,
                        "ema_fast": tech.ema_fast,
                        "ema_slow": tech.ema_slow,
                        "long_pct": sent.long_pct if sent else None,
                        "short_pct": sent.short_pct if sent else None,
                        "news_polarity": sent.news_polarity if sent else 0.0,
                        "sentiment_source": sent.source if sent else "Live OANDA Candles Only",
                    }
                )

            audit_rows = [
                {
                    "timestamp": r.timestamp.isoformat(),
                    "symbol": r.symbol,
                    "bot_state": r.bot_state.value,
                    "decision": r.decision.value,
                    "reason": r.reason,
                    "trade_id": r.trade_id,
                    "indicators": r.indicators_snapshot,
                }
                for r in reversed(engine.audit_logger.latest(30))
            ]

            notifications = [
                {
                    "timestamp": n.timestamp.isoformat(),
                    "severity": n.severity,
                    "title": n.title,
                    "message": n.message,
                }
                for n in reversed(engine.notifier.sent[-15:])
            ]

            ledger_rows = [
                {
                    "entry_id": e.entry_id,
                    "entry_type": e.entry_type.value,
                    "amount": float(e.amount),
                    "balance_after": float(e.balance_after),
                    "reference_id": e.reference_id,
                    "metadata": e.metadata,
                    "created_at": e.created_at.isoformat(),
                }
                for e in reversed(wallet.ledger[-25:])
            ]

            prompt_rows = [
                self._serialize_prompt(p)
                for p in reversed(self.prompts_by_user.get(user.user_id, [])[-20:])
            ]

            kyc_verified = user.kyc_status == KycStatus.VERIFIED
            wallet_funded = wallet.total_balance > 0
            bot_allocated = wallet.allocated_capital > 0
            bot_active = engine.state in {BotState.ACTIVE, BotState.PAUSED_NEWS, BotState.PAUSED_SESSION}

            if not kyc_verified:
                current_step = 2
            elif not wallet_funded:
                current_step = 3
            elif not bot_active:
                current_step = 4
            else:
                current_step = 5

            return {
                "timestamp": now.isoformat(),
                "step_counter": self.step_counter,
                "user": UserAuthKycService.serialize_user(user),
                "onboarding": {
                    "registered": True,
                    "kyc_verified": kyc_verified,
                    "wallet_funded": wallet_funded,
                    "bot_allocated": bot_allocated,
                    "bot_active": bot_active,
                    "current_step": current_step,
                },
                "bot": {
                    "bot_id": engine.config.bot_id,
                    "state": engine.state.value,
                    "magic_number": engine.config.magic_number,
                    "target_pairs": list(engine.config.target_pairs),
                    "available_pairs": list(self.pairs),
                    "lot_tier": engine.config.lot_tier.value,
                    "risk_per_trade_pct": round(engine.config.risk_per_trade_pct * 100, 2),
                    "max_daily_drawdown_pct": round(engine.config.max_daily_drawdown_pct * 100, 2),
                    "sl_pips": engine.config.sl_pips,
                    "tp_pips": engine.config.tp_pips,
                    "max_spread_pips": engine.config.max_spread_pips,
                    "news_blackout_minutes": engine.config.news_blackout_minutes,
                    "sentiment_mode": engine.config.sentiment_mode.value,
                    "daily_realized_pnl": float(engine.drawdown_guard.daily_realized_pnl),
                    "floating_pnl": float(floating_total),
                },
                "broker": self.get_broker_status(),
                "wallet": {
                    "wallet_id": wallet.wallet_id,
                    "currency": wallet.currency,
                    "total_balance": float(wallet.total_balance),
                    "allocated_capital": float(wallet.allocated_capital),
                    "locked_margin": float(wallet.locked_margin),
                    "available_for_withdrawal": float(wallet.available_for_withdrawal),
                    "free_margin_in_pool": float(wallet.free_margin_in_pool),
                    "ledger": ledger_rows,
                },
                "prompts": prompt_rows,
                "live_feeds": self.live_hub.get_status_payload(now),
                "payments": {
                    "paystack": self.paystack.public_status(),
                },
                "gmail_auth": self.gmail_auth.public_status(),
                "currency_strength": strength_scores,
                "markets": market_rows,
                "open_positions": open_rows,
                "closed_trades": closed_rows,
                "audit_logs": audit_rows,
                "notifications": notifications,
            }


# Backwards-compatible alias
LiveSimulationRuntime = MultiUserTradingRuntime


def create_handler(runtime: MultiUserTradingRuntime):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # Keep stdout clean

        def _extract_token(self) -> str | None:
            auth_header = self.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                return auth_header[7:].strip()
            cookie_header = self.headers.get("Cookie", "")
            if cookie_header:
                cookie = SimpleCookie()
                cookie.load(cookie_header)
                morsel = cookie.get(SESSION_COOKIE_NAME)
                if morsel is not None:
                    return morsel.value
            return None

        def _require_user(self) -> UserAccount:
            token = self._extract_token()
            user = runtime.auth_service.get_user_by_token(token)
            if user is None:
                raise AuthenticationError("Please sign in or register an account to continue.")
            return user

        def _send_json(
            self,
            payload: dict[str, Any],
            status: int = HTTPStatus.OK,
            set_cookie: str | None = None,
        ) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if set_cookie is not None:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(body)

        def _read_raw_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return b""
            return self.rfile.read(length)

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_raw_body()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def _session_cookie(self, token: str) -> str:
            max_age = UserAuthKycService.SESSION_TTL_DAYS * 86400
            return f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"

        def _clear_session_cookie(self) -> str:
            return f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"

        def do_GET(self) -> None:
            try:
                if self.path == "/" or self.path.startswith("/?"):
                    html_path = STATIC_DIR / "index.html"
                    body = html_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/schema" or self.path.startswith("/schema?"):
                    html_path = STATIC_DIR / "schema.html"
                    body = html_path.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/api/schema":
                    with runtime.lock:
                        pg_schema = parse_postgres_migrations()
                        sqlite_schema = inspect_sqlite_schema(
                            runtime.store._conn if runtime.store is not None else None,
                            runtime.store.db_path if runtime.store is not None else ":memory:",
                        )
                    self._send_json({"postgres": pg_schema, "sqlite": sqlite_schema})
                    return

                if self.path == "/api/auth/config":
                    self._send_json(
                        {
                            "gmail_auth": runtime.gmail_auth.public_status(),
                            "paystack": runtime.paystack.public_status(),
                        }
                    )
                    return

                if self.path == "/api/payments/paystack/config":
                    self._send_json(runtime.paystack.public_status())
                    return

                if self.path == "/api/auth/me":
                    token = self._extract_token()
                    user = runtime.auth_service.get_user_by_token(token)
                    if user is None:
                        self._send_json({"authenticated": False})
                        return
                    self._send_json(
                        {
                            "authenticated": True,
                            "user": UserAuthKycService.serialize_user(user),
                        }
                    )
                    return

                if self.path == "/api/feeds/status":
                    self._send_json(runtime.live_hub.get_status_payload())
                    return

                if self.path == "/api/state":
                    user = self._require_user()
                    self._send_json(runtime.get_snapshot(user))
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except AuthenticationError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.UNAUTHORIZED)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:
            try:
                # Webhook needs exact raw bytes for HMAC-SHA512 verification
                if self.path == "/api/payments/paystack/webhook":
                    raw_body = self._read_raw_body()
                    sig = self.headers.get("X-Paystack-Signature", "")
                    res = runtime.handle_paystack_webhook(raw_body, sig)
                    self._send_json(res)
                    return

                data = self._read_json()

                # Public auth endpoints
                if self.path == "/api/auth/register":
                    user, token = runtime.register_user(
                        email=str(data.get("email", "")),
                        full_name=str(data.get("full_name", "")),
                        password=str(data.get("password", "")),
                        accept_risk_disclosure=bool(data.get("accept_risk_disclosure", False)),
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "token": token,
                            "user": UserAuthKycService.serialize_user(user),
                            "message": "Registration successful! Complete KYC verification to fund your wallet and trade.",
                        },
                        status=HTTPStatus.CREATED,
                        set_cookie=self._session_cookie(token),
                    )
                    return

                if self.path == "/api/auth/login":
                    user, token = runtime.login_user(
                        email=str(data.get("email", "")),
                        password=str(data.get("password", "")),
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "token": token,
                            "user": UserAuthKycService.serialize_user(user),
                        },
                        set_cookie=self._session_cookie(token),
                    )
                    return

                if self.path == "/api/auth/gmail/request-code":
                    res = runtime.request_gmail_otp(
                        email=str(data.get("email", "")),
                        full_name=str(data.get("full_name", "")),
                        accept_risk_disclosure=bool(data.get("accept_risk_disclosure", False)),
                    )
                    self._send_json({"ok": True, **res})
                    return

                if self.path == "/api/auth/gmail/verify-code":
                    user, token, is_new = runtime.verify_gmail_otp(
                        challenge_id=str(data.get("challenge_id", "")),
                        code=str(data.get("code", "")),
                    )
                    msg = (
                        "Gmail registration verified! Complete KYC to fund your wallet and trade."
                        if is_new
                        else f"Signed in with Gmail as {user.full_name}!"
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "token": token,
                            "is_new_user": is_new,
                            "user": UserAuthKycService.serialize_user(user),
                            "message": msg,
                        },
                        status=HTTPStatus.CREATED if is_new else HTTPStatus.OK,
                        set_cookie=self._session_cookie(token),
                    )
                    return

                if self.path == "/api/auth/google":
                    user, token, is_new = runtime.authenticate_google_token(
                        id_token=str(data.get("id_token", "")),
                        accept_risk_disclosure=bool(data.get("accept_risk_disclosure", True)),
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "token": token,
                            "is_new_user": is_new,
                            "user": UserAuthKycService.serialize_user(user),
                            "message": "Authenticated via Google Sign-In!",
                        },
                        status=HTTPStatus.CREATED if is_new else HTTPStatus.OK,
                        set_cookie=self._session_cookie(token),
                    )
                    return

                if self.path == "/api/auth/smtp/config":
                    status_info = runtime.configure_smtp(data)
                    self._send_json(
                        {
                            "ok": True,
                            "smtp": status_info,
                            "message": "Gmail SMTP settings saved for this session.",
                        }
                    )
                    return

                if self.path == "/api/auth/logout":
                    runtime.logout_user(self._extract_token())
                    self._send_json({"ok": True}, set_cookie=self._clear_session_cookie())
                    return

                # Authenticated endpoints
                user = self._require_user()

                if self.path == "/api/kyc/submit":
                    updated = runtime.submit_kyc(
                        user=user,
                        document_type=str(data.get("document_type", "")),
                        document_number=str(data.get("document_number", "")),
                        country=str(data.get("country", "")),
                        date_of_birth=str(data.get("date_of_birth", "")),
                        residential_address=str(data.get("residential_address", "")),
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "user": UserAuthKycService.serialize_user(updated),
                            "message": "KYC verified! You can now fund your wallet and prompt the bot to trade.",
                        }
                    )
                    return

                if self.path == "/api/wallet/deposit":
                    amount = Decimal(str(data.get("amount", "0")))
                    method = str(data.get("method", "CARD"))
                    res = runtime.deposit_wallet(user, amount, method)
                    self._send_json({"ok": True, **res})
                    return

                if self.path == "/api/wallet/withdraw":
                    amount = Decimal(str(data.get("amount", "0")))
                    channel = str(data.get("channel", "MANUAL"))
                    res = runtime.withdraw_wallet(user, amount, channel=channel)
                    self._send_json({"ok": True, **res})
                    return

                if self.path == "/api/payments/paystack/initialize":
                    amount = Decimal(str(data.get("amount", "0")))
                    currency = data.get("currency")
                    callback_url = data.get("callback_url")
                    res = runtime.initialize_paystack_deposit(
                        user=user,
                        amount_usd=amount,
                        currency=str(currency) if currency else None,
                        callback_url=str(callback_url) if callback_url else None,
                    )
                    self._send_json({"ok": True, **res})
                    return

                if self.path == "/api/payments/paystack/verify":
                    ref = str(data.get("reference", ""))
                    res = runtime.verify_paystack_deposit(user=user, reference=ref)
                    self._send_json(
                        {
                            "ok": True,
                            **res,
                            "message": f"Paystack payment verified! +${res['credited_usd']:.2f} USD credited to wallet.",
                        }
                    )
                    return

                if self.path == "/api/wallet/allocate":
                    amount = Decimal(str(data.get("amount", "0")))
                    res = runtime.allocate_to_bot(user, amount)
                    self._send_json({"ok": True, **res})
                    return

                if self.path == "/api/wallet/deallocate":
                    raw_amt = data.get("amount")
                    amt = Decimal(str(raw_amt)) if raw_amt not in (None, "") else None
                    res = runtime.deallocate_from_bot(user, amt)
                    self._send_json({"ok": True, **res})
                    return

                if self.path == "/api/bot/prompt":
                    prompt_text = str(data.get("prompt", ""))
                    raw_alloc = data.get("allocate_amount")
                    explicit_alloc = Decimal(str(raw_alloc)) if raw_alloc not in (None, "") else None
                    res = runtime.prompt_bot(user, prompt_text, explicit_alloc)
                    self._send_json(res)
                    return

                if self.path == "/api/bot/start":
                    state = runtime.start_bot(user)
                    self._send_json({"ok": True, "state": state})
                    return

                if self.path == "/api/bot/pause":
                    state = runtime.pause_bot(user)
                    self._send_json({"ok": True, "state": state})
                    return

                if self.path == "/api/bot/emergency-stop":
                    state, closed_count = runtime.emergency_stop_bot(user)
                    self._send_json({"ok": True, "state": state, "closed": closed_count})
                    return

                if self.path == "/api/bot/config":
                    runtime.update_bot_config(user, data)
                    self._send_json({"ok": True})
                    return

                if self.path == "/api/feeds/refresh":
                    force = bool(data.get("force", True))
                    res = runtime.poll_live_feeds(force=force)
                    self._send_json(
                        {
                            "ok": True,
                            "poll_result": res,
                            "live_feeds": runtime.live_hub.get_status_payload(),
                            "message": f"Polled {len(res['polled'])} live feed(s); {len(res['skipped_cached'])} served from cache.",
                        }
                    )
                    return

                if self.path == "/api/feeds/config":
                    runtime.live_hub.configure(
                        live_mode_enabled=data.get("live_mode_enabled"),
                        alphavantage_api_key=data.get("alphavantage_api_key"),
                        finnhub_api_key=data.get("finnhub_api_key"),
                        rss_ttl_seconds=data.get("rss_ttl_seconds"),
                        calendar_ttl_seconds=data.get("calendar_ttl_seconds"),
                    )
                    if data.get("refresh_now"):
                        runtime.poll_live_feeds(force=False)
                    self._send_json(
                        {
                            "ok": True,
                            "live_feeds": runtime.live_hub.get_status_payload(),
                            "message": "Live feed settings updated.",
                        }
                    )
                    return

                if self.path == "/api/market/refresh":
                    sync_res = runtime.sync_live_market_data(force=True)
                    runtime.tick_once()
                    self._send_json(
                        {
                            "ok": bool(sync_res.get("synced")),
                            "sync": sync_res,
                            "broker": runtime.get_broker_status(),
                            "message": (
                                f"Synced live quotes from {sync_res.get('source')} ({sync_res.get('pairs', 0)} pairs)."
                                if sync_res.get("synced")
                                else (sync_res.get("error") or "OANDA market sync failed.")
                            ),
                        }
                    )
                    return

                if self.path == "/api/broker/oanda/config":
                    status_info = runtime.configure_oanda(
                        api_token=data.get("api_token"),
                        account_id=data.get("account_id"),
                        environment=data.get("environment"),
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "broker": status_info,
                            "message": f"OANDA settings updated (source: {status_info['market_data_source']}).",
                        }
                    )
                    return

                if self.path == "/api/sim/step":
                    runtime.sync_live_market_data(force=False)
                    runtime.tick_once()
                    self._send_json({"ok": True})
                    return

                self._send_json({"error": "Endpoint not found"}, status=HTTPStatus.NOT_FOUND)
            except AuthenticationError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.UNAUTHORIZED)
            except (KycRequiredError, PaystackTransferDisabledError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except (
                RegistrationError,
                PaystackError,
                SmtpNotConfiguredError,
                SmtpDeliveryError,
                ValueError,
                InvalidOperation,
                InsufficientFundsError,
            ) as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    return DashboardHandler


def run_server(host: str = "127.0.0.1", port: int = 8765, db_path: str | Path = DEFAULT_DB_PATH) -> None:
    runtime = MultiUserTradingRuntime(db_path=db_path)

    def _live_market_loop() -> None:
        # Sync strictly from live OANDA API (v20 every 15s, Exchange Rates API every 5m) and evaluate active bots
        while True:
            try:
                runtime.sync_live_market_data(force=False)
                runtime.tick_once()
            except Exception:
                pass
            time.sleep(15.0)

    def _live_feed_loop() -> None:
        # Poll due RSS feeds (3m TTL), Economic Calendar (4h TTL), JSON APIs asynchronously
        while True:
            try:
                runtime.poll_live_feeds(force=False)
            except Exception:
                pass
            time.sleep(30.0)

    threading.Thread(target=_live_market_loop, daemon=True).start()
    threading.Thread(target=_live_feed_loop, daemon=True).start()

    server = ThreadingHTTPServer((host, port), create_handler(runtime))
    print(f"Forex Bot Platform Dashboard running at http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    run_server()
