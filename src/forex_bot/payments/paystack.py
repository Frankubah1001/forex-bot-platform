from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import hmac
import json
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid

from forex_bot.shared.config import PaystackConfig


class PaystackError(Exception):
    """Raised when a Paystack API request fails or returns an invalid payload."""


class PaystackTransferDisabledError(PaystackError):
    """Raised when a transfer/payout is attempted while PAYSTACK_TRANSFERS_ENABLED is false."""


@dataclass(frozen=True)
class PaystackInitResult:
    reference: str
    authorization_url: str
    access_code: str
    amount_usd: Decimal
    charge_amount: Decimal
    amount_subunits: int
    currency: str
    environment: str
    public_key: str


@dataclass(frozen=True)
class PaystackVerifyResult:
    reference: str
    status: str
    paid_amount: Decimal
    currency: str
    credited_usd: Decimal
    customer_email: str
    channel: str
    gateway_response: str
    paid_at: str | None = None
    metadata: dict[str, Any] | None = None


PaystackHttpFn = Callable[[str, str, dict[str, str], bytes | None, int], tuple[int, bytes]]


def _default_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: int = 12,
) -> tuple[int, bytes]:
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except HTTPError as err:
        return err.code, err.read()


class PaystackClient:
    """Paystack REST API client for transaction initialization, verification, and HMAC-SHA512 webhooks."""

    BASE_URL = "https://api.paystack.co"

    def __init__(
        self,
        config: PaystackConfig,
        http_fn: PaystackHttpFn = _default_http_request,
        timeout: int = 12,
    ) -> None:
        self.config = config
        self.http_fn = http_fn
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        if not self.config.secret_key:
            raise PaystackError("Paystack secret key is not configured.")
        return {
            "Authorization": f"Bearer {self.config.secret_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ForexBotPlatform/1.0",
        }

    def _call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        status_code, raw = self.http_fn(method, f"{self.BASE_URL}{path}", self._headers(), body, self.timeout)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise PaystackError(f"Paystack returned non-JSON response (HTTP {status_code}).") from exc

        if status_code >= 400 or not data.get("status"):
            msg = data.get("message") or f"Paystack request failed (HTTP {status_code})."
            raise PaystackError(str(msg))
        return data

    def compute_charge_amount(self, amount_usd: Decimal, currency: str | None = None) -> tuple[Decimal, int, str]:
        if amount_usd <= 0:
            raise ValueError("Deposit amount must be positive.")
        ccy = (currency or self.config.currency or "NGN").strip().upper()
        if ccy == "USD":
            charge_major = amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        elif ccy == "NGN":
            charge_major = (amount_usd * self.config.ngn_per_usd).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            charge_major = amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        subunits = int((charge_major * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return charge_major, subunits, ccy

    def initialize_transaction(
        self,
        email: str,
        amount_usd: Decimal,
        currency: str | None = None,
        reference: str | None = None,
        callback_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PaystackInitResult:
        if not self.config.is_configured:
            raise PaystackError("Paystack keys are not configured. Set PAYSTACK_PUBLIC_KEY and PAYSTACK_SECRET_KEY.")

        charge_major, subunits, ccy = self.compute_charge_amount(amount_usd, currency)
        ref = reference or f"fbp-{self.config.environment}-{uuid.uuid4().hex[:12]}"
        meta = dict(metadata or {})
        meta.update(
            {
                "amount_usd": str(amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "charge_currency": ccy,
                "environment": self.config.environment,
            }
        )

        req_payload: dict[str, Any] = {
            "email": email.strip().lower(),
            "amount": subunits,
            "currency": ccy,
            "reference": ref,
            "metadata": meta,
        }
        if callback_url:
            req_payload["callback_url"] = callback_url

        resp = self._call("POST", "/transaction/initialize", req_payload)
        d = resp.get("data") or {}
        return PaystackInitResult(
            reference=str(d.get("reference") or ref),
            authorization_url=str(d.get("authorization_url") or ""),
            access_code=str(d.get("access_code") or ""),
            amount_usd=amount_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            charge_amount=charge_major,
            amount_subunits=subunits,
            currency=ccy,
            environment=self.config.environment,
            public_key=self.config.public_key,
        )

    def verify_transaction(self, reference: str) -> PaystackVerifyResult:
        cleaned_ref = reference.strip()
        if not cleaned_ref:
            raise ValueError("Paystack transaction reference is required.")
        resp = self._call("GET", f"/transaction/verify/{quote(cleaned_ref, safe='')}")
        d = resp.get("data") or {}
        tx_status = str(d.get("status") or "").lower()
        paid_subunits = int(d.get("amount") or 0)
        paid_major = (Decimal(paid_subunits) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ccy = str(d.get("currency") or self.config.currency).upper()
        meta = d.get("metadata") if isinstance(d.get("metadata"), dict) else {}

        if ccy == "USD":
            credited_usd = paid_major
        elif meta.get("amount_usd"):
            try:
                credited_usd = Decimal(str(meta["amount_usd"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            except Exception:
                credited_usd = (paid_major / self.config.ngn_per_usd).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        elif ccy == "NGN":
            credited_usd = (paid_major / self.config.ngn_per_usd).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            credited_usd = paid_major

        customer = d.get("customer") if isinstance(d.get("customer"), dict) else {}
        return PaystackVerifyResult(
            reference=str(d.get("reference") or cleaned_ref),
            status=tx_status,
            paid_amount=paid_major,
            currency=ccy,
            credited_usd=credited_usd,
            customer_email=str(customer.get("email") or "").strip().lower(),
            channel=str(d.get("channel") or "paystack"),
            gateway_response=str(d.get("gateway_response") or ""),
            paid_at=d.get("paid_at"),
            metadata=meta,
        )

    def verify_webhook_signature(self, raw_body: bytes, signature_header: str) -> bool:
        if not self.config.secret_key or not signature_header:
            return False
        expected = hmac.new(
            self.config.secret_key.encode("utf-8"),
            raw_body,
            hashlib.sha512,
        ).hexdigest()
        return hmac.compare_digest(expected, signature_header.strip())

    def initiate_transfer(self, amount_usd: Decimal, recipient_code: str, reason: str = "Wallet withdrawal") -> dict[str, Any]:
        if not self.config.transfers_enabled:
            raise PaystackTransferDisabledError(
                "Automated Paystack transfers are disabled (PAYSTACK_TRANSFERS_ENABLED=false)."
            )
        charge_major, subunits, ccy = self.compute_charge_amount(amount_usd)
        return self._call(
            "POST",
            "/transfer",
            {
                "source": "balance",
                "amount": subunits,
                "recipient": recipient_code,
                "reason": reason,
                "currency": ccy,
            },
        )

    def public_status(self) -> dict[str, Any]:
        return {
            "configured": self.config.is_configured,
            "environment": self.config.environment,
            "is_live": self.config.is_live,
            "public_key": self.config.public_key,
            "transfers_enabled": self.config.transfers_enabled,
            "currency": self.config.currency,
            "ngn_per_usd": float(self.config.ngn_per_usd),
        }
