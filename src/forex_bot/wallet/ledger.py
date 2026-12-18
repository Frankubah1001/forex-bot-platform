from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from forex_bot.shared.models import LedgerEntry, LedgerEntryType


class InsufficientFundsError(Exception):
    """Raised when a wallet lacks available funds for allocation, margin, or withdrawal."""


@dataclass
class WalletAccount:
    wallet_id: str
    user_id: str
    currency: str = "USD"
    total_balance: Decimal = Decimal("0")
    allocated_capital: Decimal = Decimal("0")
    locked_margin: Decimal = Decimal("0")
    ledger: list[LedgerEntry] = field(default_factory=list)

    @property
    def available_for_withdrawal(self) -> Decimal:
        """Funds not locked as active margin (and not allocated to active bots if reserved)."""
        return self.total_balance - max(self.locked_margin, self.allocated_capital)

    @property
    def free_margin_in_pool(self) -> Decimal:
        """Unencumbered capital inside the bot-allocated pool."""
        return max(Decimal("0"), self.allocated_capital - self.locked_margin)


class WalletLedgerService:
    """In-memory double-entry ledger matching the PostgreSQL wallets/ledger_entries schema.

    Guarantees:
    - Idempotent deposits / settlements via idempotency_key.
    - Users can never withdraw funds currently locked in active margin or bot allocation.
    - Every balance change appends an immutable LedgerEntry.
    """

    def __init__(self) -> None:
        self._wallets: dict[str, WalletAccount] = {}
        self._seen_keys: set[str] = set()

    def create_wallet(self, user_id: str, currency: str = "USD", wallet_id: str | None = None) -> WalletAccount:
        wid = wallet_id or str(uuid.uuid4())
        wallet = WalletAccount(wallet_id=wid, user_id=user_id, currency=currency)
        self._wallets[wid] = wallet
        return wallet

    def get_wallet(self, wallet_id: str) -> WalletAccount:
        if wallet_id not in self._wallets:
            raise KeyError(f"Wallet '{wallet_id}' not found.")
        return self._wallets[wallet_id]

    def _record(
        self,
        wallet: WalletAccount,
        entry_type: LedgerEntryType,
        amount: Decimal,
        reference_id: str,
        idempotency_key: str,
        metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        entry = LedgerEntry(
            entry_id=str(uuid.uuid4()),
            wallet_id=wallet.wallet_id,
            entry_type=entry_type,
            amount=amount,
            balance_after=wallet.total_balance,
            reference_id=reference_id,
            idempotency_key=idempotency_key,
            metadata=metadata or {},
        )
        wallet.ledger.append(entry)
        self._seen_keys.add(idempotency_key)
        return entry

    def deposit(
        self,
        wallet_id: str,
        amount: Decimal,
        reference_id: str,
        idempotency_key: str,
    ) -> LedgerEntry | None:
        if amount <= 0:
            raise ValueError("Deposit amount must be positive.")
        if idempotency_key in self._seen_keys:
            return None  # Idempotent webhook replay

        wallet = self.get_wallet(wallet_id)
        wallet.total_balance += amount
        return self._record(wallet, LedgerEntryType.DEPOSIT, amount, reference_id, idempotency_key)

    def allocate_to_bot(
        self,
        wallet_id: str,
        bot_id: str,
        amount: Decimal,
        idempotency_key: str,
    ) -> LedgerEntry | None:
        if amount <= 0:
            raise ValueError("Allocation amount must be positive.")
        if idempotency_key in self._seen_keys:
            return None

        wallet = self.get_wallet(wallet_id)
        if amount > wallet.available_for_withdrawal:
            raise InsufficientFundsError(
                f"Cannot allocate {amount}; available unallocated balance is {wallet.available_for_withdrawal}."
            )
        wallet.allocated_capital += amount
        return self._record(wallet, LedgerEntryType.BOT_ALLOCATE, amount, bot_id, idempotency_key)

    def deallocate_from_bot(
        self,
        wallet_id: str,
        bot_id: str,
        amount: Decimal,
        idempotency_key: str,
    ) -> LedgerEntry | None:
        if amount <= 0:
            raise ValueError("Deallocation amount must be positive.")
        if idempotency_key in self._seen_keys:
            return None

        wallet = self.get_wallet(wallet_id)
        if amount > wallet.free_margin_in_pool:
            raise InsufficientFundsError(
                f"Cannot release {amount}; only {wallet.free_margin_in_pool} is free of active margin."
            )
        wallet.allocated_capital -= amount
        return self._record(wallet, LedgerEntryType.BOT_DEALLOCATE, -amount, bot_id, idempotency_key)

    def lock_margin(
        self,
        wallet_id: str,
        trade_id: str,
        margin_amount: Decimal,
        idempotency_key: str,
    ) -> LedgerEntry | None:
        if margin_amount <= 0:
            raise ValueError("Margin amount must be positive.")
        if idempotency_key in self._seen_keys:
            return None

        wallet = self.get_wallet(wallet_id)
        if margin_amount > wallet.free_margin_in_pool:
            raise InsufficientFundsError(
                f"Insufficient free margin: required {margin_amount}, available {wallet.free_margin_in_pool}."
            )
        wallet.locked_margin += margin_amount
        return self._record(wallet, LedgerEntryType.MARGIN_LOCK, margin_amount, trade_id, idempotency_key)

    def release_margin_and_settle_pnl(
        self,
        wallet_id: str,
        trade_id: str,
        margin_amount: Decimal,
        realized_pnl: Decimal,
        idempotency_key: str,
    ) -> None:
        if idempotency_key in self._seen_keys:
            return

        wallet = self.get_wallet(wallet_id)
        release = min(margin_amount, wallet.locked_margin)
        wallet.locked_margin -= release
        self._record(
            wallet,
            LedgerEntryType.MARGIN_RELEASE,
            -release,
            trade_id,
            f"{idempotency_key}:margin",
        )

        # Apply realized PnL to both total_balance and allocated_capital (clamped at 0)
        wallet.total_balance = max(Decimal("0"), wallet.total_balance + realized_pnl)
        wallet.allocated_capital = max(Decimal("0"), wallet.allocated_capital + realized_pnl)
        self._record(
            wallet,
            LedgerEntryType.REALIZED_PNL,
            realized_pnl,
            trade_id,
            idempotency_key,
        )

    def withdraw(
        self,
        wallet_id: str,
        amount: Decimal,
        reference_id: str,
        idempotency_key: str,
    ) -> LedgerEntry | None:
        if amount <= 0:
            raise ValueError("Withdrawal amount must be positive.")
        if idempotency_key in self._seen_keys:
            return None

        wallet = self.get_wallet(wallet_id)
        if amount > wallet.available_for_withdrawal:
            raise InsufficientFundsError(
                f"Withdrawal of {amount} denied; withdrawable balance is {wallet.available_for_withdrawal} "
                f"(locked_margin={wallet.locked_margin}, allocated_capital={wallet.allocated_capital})."
            )
        wallet.total_balance -= amount
        return self._record(
            wallet,
            LedgerEntryType.WITHDRAWAL_SETTLED,
            -amount,
            reference_id,
            idempotency_key,
        )
