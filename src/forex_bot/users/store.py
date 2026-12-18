from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Any

from forex_bot.shared.models import (
    BotConfig,
    BotPromptRecord,
    KycDocumentType,
    KycStatus,
    KycSubmission,
    LedgerEntry,
    LedgerEntryType,
    LotTier,
    SentimentMode,
    UserAccount,
)
from forex_bot.users.service import UserAuthKycService
from forex_bot.wallet.ledger import WalletAccount, WalletLedgerService


class PlatformStateStore:
    """Zero-dependency SQLite persistence for users, KYC, sessions, wallets, ledger, bots, and prompts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                wallet_id TEXT NOT NULL,
                kyc_status TEXT NOT NULL,
                kyc_json TEXT,
                risk_disclosure_accepted_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS wallets (
                wallet_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                total_balance TEXT NOT NULL,
                allocated_capital TEXT NOT NULL,
                locked_margin TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ledger_entries (
                entry_id TEXT PRIMARY KEY,
                wallet_id TEXT NOT NULL,
                entry_type TEXT NOT NULL,
                amount TEXT NOT NULL,
                balance_after TEXT NOT NULL,
                reference_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                metadata_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bot_configs (
                user_id TEXT PRIMARY KEY,
                bot_id TEXT NOT NULL,
                wallet_id TEXT NOT NULL,
                magic_number INTEGER NOT NULL UNIQUE,
                allocated_capital TEXT NOT NULL,
                target_pairs_json TEXT NOT NULL,
                lot_tier TEXT NOT NULL,
                risk_per_trade_pct REAL NOT NULL,
                max_daily_drawdown_pct REAL NOT NULL,
                sl_pips REAL NOT NULL,
                tp_pips REAL NOT NULL,
                max_spread_pips REAL NOT NULL,
                sentiment_mode TEXT NOT NULL,
                desired_active INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS bot_prompts (
                prompt_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                bot_id TEXT NOT NULL,
                prompt_text TEXT NOT NULL,
                action TEXT NOT NULL,
                summary TEXT NOT NULL,
                allocated_delta TEXT NOT NULL,
                applied_changes_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paystack_transactions (
                reference TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                wallet_id TEXT NOT NULL,
                amount_usd TEXT NOT NULL,
                charge_amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                status TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT '',
                environment TEXT NOT NULL DEFAULT 'live',
                created_at TEXT NOT NULL,
                verified_at TEXT
            );
            """
        )
        # Safe additive migrations for existing SQLite databases
        existing_user_cols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "email_verified" not in existing_user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0")
        if "auth_provider" not in existing_user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN auth_provider TEXT NOT NULL DEFAULT 'password'")
        self._conn.commit()

    def save_user(self, user: UserAccount) -> None:
        kyc_json: str | None = None
        if user.kyc_submission is not None:
            sub = user.kyc_submission
            kyc_json = json.dumps(
                {
                    "document_type": sub.document_type.value,
                    "document_number": sub.document_number,
                    "country": sub.country,
                    "date_of_birth": sub.date_of_birth,
                    "residential_address": sub.residential_address,
                    "submitted_at": sub.submitted_at.isoformat(),
                    "verified_at": sub.verified_at.isoformat() if sub.verified_at else None,
                    "reviewer_notes": sub.reviewer_notes,
                }
            )
        self._conn.execute(
            """
            INSERT INTO users (
                user_id, email, full_name, password_hash, password_salt, wallet_id,
                kyc_status, kyc_json, risk_disclosure_accepted_at, email_verified,
                auth_provider, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name=excluded.full_name,
                kyc_status=excluded.kyc_status,
                kyc_json=excluded.kyc_json,
                email_verified=excluded.email_verified,
                auth_provider=excluded.auth_provider,
                updated_at=excluded.updated_at
            """,
            (
                user.user_id,
                user.email,
                user.full_name,
                user.password_hash,
                user.password_salt,
                user.wallet_id,
                user.kyc_status.value,
                kyc_json,
                user.risk_disclosure_accepted_at.isoformat() if user.risk_disclosure_accepted_at else None,
                1 if user.email_verified else 0,
                user.auth_provider,
                user.created_at.isoformat(),
                user.updated_at.isoformat(),
            ),
        )
        self._conn.commit()

    def save_paystack_tx(
        self,
        reference: str,
        user_id: str,
        wallet_id: str,
        amount_usd: Decimal,
        charge_amount: Decimal,
        currency: str,
        status: str,
        channel: str = "",
        environment: str = "live",
        created_at: str | None = None,
        verified_at: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO paystack_transactions (
                reference, user_id, wallet_id, amount_usd, charge_amount,
                currency, status, channel, environment, created_at, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(reference) DO UPDATE SET
                status=excluded.status,
                channel=excluded.channel,
                verified_at=excluded.verified_at
            """,
            (
                reference,
                user_id,
                wallet_id,
                str(amount_usd),
                str(charge_amount),
                currency,
                status,
                channel,
                environment,
                created_at or datetime.now().isoformat(),
                verified_at,
            ),
        )
        self._conn.commit()

    def get_paystack_tx(self, reference: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM paystack_transactions WHERE reference = ?",
            (reference,),
        ).fetchone()
        return dict(row) if row is not None else None

    def save_sessions(self, auth_service: UserAuthKycService) -> None:
        self._conn.execute("DELETE FROM sessions")
        for tok, uid, exp in auth_service.list_sessions():
            self._conn.execute(
                "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
                (tok, uid, exp.isoformat()),
            )
        self._conn.commit()

    def save_wallet(self, wallet: WalletAccount) -> None:
        self._conn.execute(
            """
            INSERT INTO wallets (wallet_id, user_id, currency, total_balance, allocated_capital, locked_margin)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(wallet_id) DO UPDATE SET
                total_balance=excluded.total_balance,
                allocated_capital=excluded.allocated_capital,
                locked_margin=excluded.locked_margin
            """,
            (
                wallet.wallet_id,
                wallet.user_id,
                wallet.currency,
                str(wallet.total_balance),
                str(wallet.allocated_capital),
                str(wallet.locked_margin),
            ),
        )
        for entry in wallet.ledger:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO ledger_entries (
                    entry_id, wallet_id, entry_type, amount, balance_after,
                    reference_id, idempotency_key, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.entry_id,
                    entry.wallet_id,
                    entry.entry_type.value,
                    str(entry.amount),
                    str(entry.balance_after),
                    entry.reference_id,
                    entry.idempotency_key,
                    json.dumps(entry.metadata),
                    entry.created_at.isoformat(),
                ),
            )
        self._conn.commit()

    def save_bot_config(self, config: BotConfig, desired_active: bool) -> None:
        self._conn.execute(
            """
            INSERT INTO bot_configs (
                user_id, bot_id, wallet_id, magic_number, allocated_capital,
                target_pairs_json, lot_tier, risk_per_trade_pct, max_daily_drawdown_pct,
                sl_pips, tp_pips, max_spread_pips, sentiment_mode, desired_active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                allocated_capital=excluded.allocated_capital,
                target_pairs_json=excluded.target_pairs_json,
                lot_tier=excluded.lot_tier,
                risk_per_trade_pct=excluded.risk_per_trade_pct,
                max_daily_drawdown_pct=excluded.max_daily_drawdown_pct,
                sl_pips=excluded.sl_pips,
                tp_pips=excluded.tp_pips,
                max_spread_pips=excluded.max_spread_pips,
                sentiment_mode=excluded.sentiment_mode,
                desired_active=excluded.desired_active
            """,
            (
                config.user_id,
                config.bot_id,
                config.wallet_id,
                config.magic_number,
                str(config.allocated_capital),
                json.dumps(config.target_pairs),
                config.lot_tier.value,
                config.risk_per_trade_pct,
                config.max_daily_drawdown_pct,
                config.sl_pips,
                config.tp_pips,
                config.max_spread_pips,
                config.sentiment_mode.value,
                1 if desired_active else 0,
            ),
        )
        self._conn.commit()

    def save_prompt(self, record: BotPromptRecord) -> None:
        self._conn.execute(
            """
            INSERT OR IGNORE INTO bot_prompts (
                prompt_id, user_id, bot_id, prompt_text, action, summary,
                allocated_delta, applied_changes_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.prompt_id,
                record.user_id,
                record.bot_id,
                record.prompt_text,
                record.action,
                record.summary,
                str(record.allocated_delta),
                json.dumps(record.applied_changes),
                record.created_at.isoformat(),
            ),
        )
        self._conn.commit()

    def load_all(
        self,
        wallet_service: WalletLedgerService,
        auth_service: UserAuthKycService,
    ) -> tuple[dict[str, tuple[BotConfig, bool]], dict[str, list[BotPromptRecord]]]:
        # 1. Wallets + ledger
        for row in self._conn.execute("SELECT * FROM wallets").fetchall():
            # Reset locked_margin to 0 on restart because paper broker open positions are in-memory
            wallet = WalletAccount(
                wallet_id=row["wallet_id"],
                user_id=row["user_id"],
                currency=row["currency"],
                total_balance=Decimal(row["total_balance"]),
                allocated_capital=Decimal(row["allocated_capital"]),
                locked_margin=Decimal("0"),
            )
            wallet_service._wallets[wallet.wallet_id] = wallet

        for row in self._conn.execute("SELECT * FROM ledger_entries ORDER BY created_at ASC").fetchall():
            wallet = wallet_service._wallets.get(row["wallet_id"])
            if not wallet:
                continue
            entry = LedgerEntry(
                entry_id=row["entry_id"],
                wallet_id=row["wallet_id"],
                entry_type=LedgerEntryType(row["entry_type"]),
                amount=Decimal(row["amount"]),
                balance_after=Decimal(row["balance_after"]),
                reference_id=row["reference_id"],
                idempotency_key=row["idempotency_key"],
                created_at=datetime.fromisoformat(row["created_at"]),
                metadata=json.loads(row["metadata_json"]),
            )
            wallet.ledger.append(entry)
            wallet_service._seen_keys.add(entry.idempotency_key)

        # 2. Users + KYC
        for row in self._conn.execute("SELECT * FROM users").fetchall():
            kyc_sub: KycSubmission | None = None
            if row["kyc_json"]:
                kd: dict[str, Any] = json.loads(row["kyc_json"])
                kyc_sub = KycSubmission(
                    document_type=KycDocumentType(kd["document_type"]),
                    document_number=kd["document_number"],
                    country=kd["country"],
                    date_of_birth=kd["date_of_birth"],
                    residential_address=kd["residential_address"],
                    submitted_at=datetime.fromisoformat(kd["submitted_at"]),
                    verified_at=datetime.fromisoformat(kd["verified_at"]) if kd.get("verified_at") else None,
                    reviewer_notes=kd.get("reviewer_notes", ""),
                )
            user = UserAccount(
                user_id=row["user_id"],
                email=row["email"],
                full_name=row["full_name"],
                password_hash=row["password_hash"],
                password_salt=row["password_salt"],
                wallet_id=row["wallet_id"],
                kyc_status=KycStatus(row["kyc_status"]),
                kyc_submission=kyc_sub,
                risk_disclosure_accepted_at=(
                    datetime.fromisoformat(row["risk_disclosure_accepted_at"])
                    if row["risk_disclosure_accepted_at"]
                    else None
                ),
                email_verified=bool(row["email_verified"]),
                auth_provider=str(row["auth_provider"] or "password"),
                created_at=datetime.fromisoformat(row["created_at"]),
                updated_at=datetime.fromisoformat(row["updated_at"]),
            )
            auth_service.load_user(user)

        # 3. Sessions
        for row in self._conn.execute("SELECT * FROM sessions").fetchall():
            auth_service.load_session(
                row["token"],
                row["user_id"],
                datetime.fromisoformat(row["expires_at"]),
            )

        # 4. Bot configs
        bot_configs: dict[str, tuple[BotConfig, bool]] = {}
        for row in self._conn.execute("SELECT * FROM bot_configs").fetchall():
            cfg = BotConfig(
                bot_id=row["bot_id"],
                user_id=row["user_id"],
                wallet_id=row["wallet_id"],
                magic_number=int(row["magic_number"]),
                allocated_capital=Decimal(row["allocated_capital"]),
                target_pairs=json.loads(row["target_pairs_json"]),
                lot_tier=LotTier(row["lot_tier"]),
                risk_per_trade_pct=float(row["risk_per_trade_pct"]),
                max_daily_drawdown_pct=float(row["max_daily_drawdown_pct"]),
                sl_pips=float(row["sl_pips"]),
                tp_pips=float(row["tp_pips"]),
                max_spread_pips=float(row["max_spread_pips"]),
                session_start_utc=0,
                session_end_utc=23,
                sentiment_mode=SentimentMode(row["sentiment_mode"]),
            )
            bot_configs[cfg.user_id] = (cfg, bool(row["desired_active"]))

        # 5. Bot prompts
        prompts_by_user: dict[str, list[BotPromptRecord]] = {}
        for row in self._conn.execute("SELECT * FROM bot_prompts ORDER BY created_at ASC").fetchall():
            rec = BotPromptRecord(
                prompt_id=row["prompt_id"],
                user_id=row["user_id"],
                bot_id=row["bot_id"],
                prompt_text=row["prompt_text"],
                action=row["action"],
                summary=row["summary"],
                allocated_delta=Decimal(row["allocated_delta"]),
                applied_changes=json.loads(row["applied_changes_json"]),
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            prompts_by_user.setdefault(rec.user_id, []).append(rec)

        return bot_configs, prompts_by_user

    def close(self) -> None:
        self._conn.close()
