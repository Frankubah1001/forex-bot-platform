-- 004_paystack_and_gmail_auth.sql
-- Adds Paystack live transaction tracking, Gmail SMTP OTP challenges, and user auth provider fields.

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS auth_provider TEXT NOT NULL DEFAULT 'password';

CREATE TABLE IF NOT EXISTS paystack_transactions (
    reference TEXT PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    wallet_id UUID NOT NULL REFERENCES wallets(id) ON DELETE RESTRICT,
    amount_usd NUMERIC(18, 6) NOT NULL CHECK (amount_usd > 0),
    charge_amount NUMERIC(18, 6) NOT NULL CHECK (charge_amount > 0),
    currency CHAR(3) NOT NULL DEFAULT 'NGN',
    status TEXT NOT NULL DEFAULT 'PENDING', -- PENDING, VERIFIED, FAILED
    channel TEXT NOT NULL DEFAULT '',
    environment TEXT NOT NULL DEFAULT 'live',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_paystack_tx_user ON paystack_transactions (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS email_otp_challenges (
    challenge_id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    mode TEXT NOT NULL, -- register, login
    code_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    attempts SMALLINT NOT NULL DEFAULT 0,
    consumed BOOLEAN NOT NULL DEFAULT FALSE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_email_otp_email ON email_otp_challenges (email, created_at DESC);
