from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import re
import secrets
from typing import Any
import uuid

from forex_bot.shared.models import KycDocumentType, KycStatus, KycSubmission, UserAccount
from forex_bot.wallet.ledger import WalletAccount, WalletLedgerService


class AuthenticationError(Exception):
    """Raised when credentials or session tokens are invalid or missing."""


class RegistrationError(ValueError):
    """Raised when user registration input is invalid or email is already registered."""


class KycRequiredError(Exception):
    """Raised when a user attempts wallet funding or trading before KYC is verified."""


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOC_NUM_RE = re.compile(r"^[A-Za-z0-9\- ]{5,32}$")


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120_000)
    return dk.hex()


def _mask_document_number(doc_num: str) -> str:
    cleaned = doc_num.strip()
    if len(cleaned) <= 4:
        return "*" * len(cleaned)
    return ("*" * (len(cleaned) - 4)) + cleaned[-4:]


def _calculate_age(dob: date, today: date) -> int:
    years = today.year - dob.year
    if (today.month, today.day) < (dob.month, dob.day):
        years -= 1
    return years


class UserAuthKycService:
    """Manages user registration, password auth, sessions, and KYC verification lifecycle."""

    SESSION_TTL_DAYS = 7

    def __init__(self, wallet_service: WalletLedgerService) -> None:
        self.wallet_service = wallet_service
        self._users_by_id: dict[str, UserAccount] = {}
        self._user_id_by_email: dict[str, str] = {}
        self._sessions: dict[str, tuple[str, datetime]] = {}  # token -> (user_id, expires_at)

    def register(
        self,
        email: str,
        full_name: str,
        password: str,
        accept_risk_disclosure: bool = True,
    ) -> tuple[UserAccount, WalletAccount, str]:
        normalized_email = email.strip().lower()
        cleaned_name = full_name.strip()

        if not _EMAIL_RE.match(normalized_email):
            raise RegistrationError("Please enter a valid email address.")
        if normalized_email in self._user_id_by_email:
            raise RegistrationError("An account with this email already exists. Please sign in.")
        if len(cleaned_name) < 2:
            raise RegistrationError("Full legal name must be at least 2 characters.")
        if len(password) < 8:
            raise RegistrationError("Password must be at least 8 characters long.")
        if not accept_risk_disclosure:
            raise RegistrationError("You must accept the Forex trading risk disclosure to register.")

        now = datetime.now(timezone.utc)
        user_id = f"usr-{uuid.uuid4().hex[:12]}"
        wallet = self.wallet_service.create_wallet(
            user_id=user_id,
            currency="USD",
            wallet_id=f"wal-{uuid.uuid4().hex[:12]}",
        )

        salt_hex = secrets.token_hex(16)
        pw_hash = _hash_password(password, salt_hex)

        user = UserAccount(
            user_id=user_id,
            email=normalized_email,
            full_name=cleaned_name,
            password_hash=pw_hash,
            password_salt=salt_hex,
            wallet_id=wallet.wallet_id,
            kyc_status=KycStatus.UNVERIFIED,
            risk_disclosure_accepted_at=now,
            created_at=now,
            updated_at=now,
        )
        self._users_by_id[user_id] = user
        self._user_id_by_email[normalized_email] = user_id
        token = self._create_session(user_id)
        return user, wallet, token

    def login(self, email: str, password: str) -> tuple[UserAccount, str]:
        normalized_email = email.strip().lower()
        user_id = self._user_id_by_email.get(normalized_email)
        if not user_id:
            raise AuthenticationError("Invalid email or password.")
        user = self._users_by_id[user_id]
        if not user.password_hash or not user.password_salt:
            raise AuthenticationError("This account uses Gmail Auth. Please sign in with Gmail verification.")
        expected = _hash_password(password, user.password_salt)
        if not hmac.compare_digest(expected, user.password_hash):
            raise AuthenticationError("Invalid email or password.")
        token = self._create_session(user.user_id)
        return user, token

    def get_user_by_email(self, email: str) -> UserAccount | None:
        uid = self._user_id_by_email.get(email.strip().lower())
        return self._users_by_id.get(uid) if uid else None

    def register_or_login_gmail(
        self,
        email: str,
        full_name: str = "",
        auth_provider: str = "gmail_smtp",
        accept_risk_disclosure: bool = True,
    ) -> tuple[UserAccount, WalletAccount | None, str, bool]:
        normalized_email = email.strip().lower()
        if not _EMAIL_RE.match(normalized_email):
            raise RegistrationError("Please enter a valid Gmail / email address.")

        existing = self.get_user_by_email(normalized_email)
        if existing is not None:
            existing.email_verified = True
            existing.updated_at = datetime.now(timezone.utc)
            token = self._create_session(existing.user_id)
            return existing, None, token, False

        cleaned_name = full_name.strip() or normalized_email.split("@", 1)[0].replace(".", " ").title()
        if len(cleaned_name) < 2:
            raise RegistrationError("Full legal name must be at least 2 characters.")
        if not accept_risk_disclosure:
            raise RegistrationError("You must accept the Forex trading risk disclosure to register.")

        now = datetime.now(timezone.utc)
        user_id = f"usr-{uuid.uuid4().hex[:12]}"
        wallet = self.wallet_service.create_wallet(
            user_id=user_id,
            currency="USD",
            wallet_id=f"wal-{uuid.uuid4().hex[:12]}",
        )
        user = UserAccount(
            user_id=user_id,
            email=normalized_email,
            full_name=cleaned_name,
            password_hash="",
            password_salt="",
            wallet_id=wallet.wallet_id,
            kyc_status=KycStatus.UNVERIFIED,
            risk_disclosure_accepted_at=now,
            email_verified=True,
            auth_provider=auth_provider,
            created_at=now,
            updated_at=now,
        )
        self._users_by_id[user_id] = user
        self._user_id_by_email[normalized_email] = user_id
        token = self._create_session(user_id)
        return user, wallet, token, True

    def logout(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)

    def _create_session(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(days=self.SESSION_TTL_DAYS)
        self._sessions[token] = (user_id, expires_at)
        return token

    def get_user_by_token(self, token: str | None) -> UserAccount | None:
        if not token:
            return None
        entry = self._sessions.get(token)
        if not entry:
            return None
        user_id, expires_at = entry
        if datetime.now(timezone.utc) >= expires_at:
            self._sessions.pop(token, None)
            return None
        return self._users_by_id.get(user_id)

    def get_user(self, user_id: str) -> UserAccount:
        if user_id not in self._users_by_id:
            raise KeyError(f"User '{user_id}' not found.")
        return self._users_by_id[user_id]

    def list_users(self) -> list[UserAccount]:
        return list(self._users_by_id.values())

    def submit_kyc(
        self,
        user_id: str,
        document_type: str | KycDocumentType,
        document_number: str,
        country: str,
        date_of_birth: str,
        residential_address: str,
        auto_verify: bool = True,
    ) -> UserAccount:
        user = self.get_user(user_id)
        if user.kyc_status == KycStatus.VERIFIED:
            return user

        try:
            doc_type = (
                document_type
                if isinstance(document_type, KycDocumentType)
                else KycDocumentType(str(document_type).strip().upper())
            )
        except ValueError as exc:
            raise ValueError(
                "Invalid document type. Choose PASSPORT, NATIONAL_ID, or DRIVERS_LICENSE."
            ) from exc

        cleaned_doc_num = document_number.strip()
        if not _DOC_NUM_RE.match(cleaned_doc_num):
            raise ValueError("Document number must be 5-32 alphanumeric characters.")

        cleaned_country = country.strip()
        if len(cleaned_country) < 2:
            raise ValueError("Please provide your country of residence.")

        cleaned_address = residential_address.strip()
        if len(cleaned_address) < 8:
            raise ValueError("Please provide your full residential address (at least 8 characters).")

        try:
            dob = date.fromisoformat(date_of_birth.strip())
        except ValueError as exc:
            raise ValueError("Date of birth must be in YYYY-MM-DD format.") from exc

        today = datetime.now(timezone.utc).date()
        age = _calculate_age(dob, today)
        if age < 18:
            raise ValueError("You must be at least 18 years old to pass KYC and trade Forex.")
        if age > 120:
            raise ValueError("Please enter a valid date of birth.")

        now = datetime.now(timezone.utc)
        submission = KycSubmission(
            document_type=doc_type,
            document_number=cleaned_doc_num,
            country=cleaned_country,
            date_of_birth=dob.isoformat(),
            residential_address=cleaned_address,
            submitted_at=now,
        )
        user.kyc_submission = submission
        user.kyc_status = KycStatus.PENDING
        user.updated_at = now

        if auto_verify:
            submission.verified_at = now
            submission.reviewer_notes = "Automated identity, document format, and age (18+) checks passed."
            user.kyc_status = KycStatus.VERIFIED
            user.updated_at = now

        return user

    def review_kyc(self, user_id: str, approve: bool, notes: str = "") -> UserAccount:
        user = self.get_user(user_id)
        if user.kyc_submission is None:
            raise ValueError("User has not submitted KYC documents yet.")
        now = datetime.now(timezone.utc)
        if approve:
            user.kyc_status = KycStatus.VERIFIED
            user.kyc_submission.verified_at = now
            user.kyc_submission.reviewer_notes = notes or "KYC approved."
        else:
            user.kyc_status = KycStatus.REJECTED
            user.kyc_submission.verified_at = None
            user.kyc_submission.reviewer_notes = notes or "KYC rejected; please resubmit valid documents."
        user.updated_at = now
        return user

    def require_kyc_verified(self, user_id: str) -> UserAccount:
        user = self.get_user(user_id)
        if user.kyc_status != KycStatus.VERIFIED:
            raise KycRequiredError(
                f"KYC verification is required before funding your wallet or running the bot (current status: {user.kyc_status.value})."
            )
        return user

    def load_user(self, user: UserAccount) -> None:
        self._users_by_id[user.user_id] = user
        self._user_id_by_email[user.email.lower()] = user.user_id

    def load_session(self, token: str, user_id: str, expires_at: datetime) -> None:
        if datetime.now(timezone.utc) < expires_at and user_id in self._users_by_id:
            self._sessions[token] = (user_id, expires_at)

    def list_sessions(self) -> list[tuple[str, str, datetime]]:
        now = datetime.now(timezone.utc)
        return [(tok, uid, exp) for tok, (uid, exp) in self._sessions.items() if exp > now]

    @staticmethod
    def serialize_user(user: UserAccount) -> dict[str, Any]:
        kyc_data: dict[str, Any] | None = None
        if user.kyc_submission is not None:
            sub = user.kyc_submission
            kyc_data = {
                "document_type": sub.document_type.value,
                "document_number_masked": _mask_document_number(sub.document_number),
                "country": sub.country,
                "date_of_birth": sub.date_of_birth,
                "residential_address": sub.residential_address,
                "submitted_at": sub.submitted_at.isoformat(),
                "verified_at": sub.verified_at.isoformat() if sub.verified_at else None,
                "reviewer_notes": sub.reviewer_notes,
            }
        return {
            "user_id": user.user_id,
            "email": user.email,
            "full_name": user.full_name,
            "wallet_id": user.wallet_id,
            "email_verified": user.email_verified,
            "auth_provider": user.auth_provider,
            "kyc_status": user.kyc_status.value,
            "kyc_verified": user.kyc_status == KycStatus.VERIFIED,
            "kyc_submission": kyc_data,
            "risk_disclosure_accepted_at": (
                user.risk_disclosure_accepted_at.isoformat() if user.risk_disclosure_accepted_at else None
            ),
            "created_at": user.created_at.isoformat(),
        }
