-- 002_auth_kyc_prompts.sql
-- Adds password authentication, KYC submission records, user sessions, and bot prompt history.

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS password_hash TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS password_salt TEXT NOT NULL DEFAULT '';

CREATE TYPE kyc_document_type_enum AS ENUM ('PASSPORT', 'NATIONAL_ID', 'DRIVERS_LICENSE');

CREATE TABLE IF NOT EXISTS kyc_submissions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    document_type kyc_document_type_enum NOT NULL,
    document_number TEXT NOT NULL,
    country TEXT NOT NULL,
    date_of_birth DATE NOT NULL,
    residential_address TEXT NOT NULL,
    reviewer_notes TEXT NOT NULL DEFAULT '',
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS user_sessions (
    token TEXT PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions (user_id);

CREATE TABLE IF NOT EXISTS bot_prompts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    bot_id UUID NOT NULL REFERENCES bot_instances(id) ON DELETE CASCADE,
    prompt_text TEXT NOT NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    allocated_delta NUMERIC(18, 6) NOT NULL DEFAULT 0,
    applied_changes JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_bot_prompts_user_created ON bot_prompts (user_id, created_at DESC);
