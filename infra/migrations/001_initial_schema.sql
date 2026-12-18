-- 001_initial_schema.sql
-- PostgreSQL 16+ (with TimescaleDB extension optional for market_candles)
-- Core schema for Forex Trading Bot Platform:
--   1. Users & KYC
--   2. Double-entry Wallets & Ledger (enforcing locked_margin / withdrawal safety)
--   3. Bot Configuration & Finite State Machine state
--   4. Trades / Positions (with magic_number & idempotency_key)
--   5. Immutable Decision Audit Logs
--   6. Economic Calendar & Market Sentiment Snapshots

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- ============================================================================
-- 1. USERS & KYC
-- ============================================================================
CREATE TYPE kyc_status_enum AS ENUM ('UNVERIFIED', 'PENDING', 'VERIFIED', 'REJECTED');

CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    kyc_status kyc_status_enum NOT NULL DEFAULT 'UNVERIFIED',
    risk_disclosure_accepted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ============================================================================
-- 2. WALLETS & IMMUTABLE DOUBLE-ENTRY LEDGER
-- ============================================================================
CREATE TYPE ledger_entry_type_enum AS ENUM (
    'DEPOSIT',
    'WITHDRAWAL_REQUEST',
    'WITHDRAWAL_SETTLED',
    'BOT_ALLOCATE',
    'BOT_DEALLOCATE',
    'MARGIN_LOCK',
    'MARGIN_RELEASE',
    'REALIZED_PNL',
    'FEE'
);

CREATE TABLE wallets (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    currency CHAR(3) NOT NULL DEFAULT 'USD',
    total_balance NUMERIC(18, 6) NOT NULL DEFAULT 0 CHECK (total_balance >= 0),
    allocated_capital NUMERIC(18, 6) NOT NULL DEFAULT 0 CHECK (allocated_capital >= 0),
    locked_margin NUMERIC(18, 6) NOT NULL DEFAULT 0 CHECK (locked_margin >= 0),
    version BIGINT NOT NULL DEFAULT 0, -- optimistic concurrency control
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, currency),
    CONSTRAINT chk_wallet_margin_within_total CHECK (locked_margin <= total_balance),
    CONSTRAINT chk_wallet_allocated_within_total CHECK (allocated_capital <= total_balance)
);

CREATE TABLE ledger_entries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    wallet_id UUID NOT NULL REFERENCES wallets(id) ON DELETE RESTRICT,
    entry_type ledger_entry_type_enum NOT NULL,
    amount NUMERIC(18, 6) NOT NULL, -- signed delta
    balance_after NUMERIC(18, 6) NOT NULL,
    reference_id TEXT NOT NULL,     -- payment webhook ref, bot_id, or trade_id
    idempotency_key TEXT NOT NULL UNIQUE,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_ledger_wallet_created ON ledger_entries (wallet_id, created_at DESC);

-- ============================================================================
-- 3. BOT INSTANCES & CONFIGURATION
-- ============================================================================
CREATE TYPE bot_state_enum AS ENUM (
    'IDLE',
    'ACTIVE',
    'PAUSED_GRACEFUL',
    'PAUSED_NEWS',
    'PAUSED_SESSION',
    'STOPPED_RISK_LIMIT',
    'EMERGENCY_CLOSING',
    'ERROR_DISCONNECTED'
);

CREATE TYPE lot_tier_enum AS ENUM ('MICRO', 'MINI', 'STANDARD');
CREATE TYPE sentiment_mode_enum AS ENUM ('FOLLOW_MAJORITY', 'CONTRARIAN');

CREATE TABLE bot_instances (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    wallet_id UUID NOT NULL REFERENCES wallets(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    status bot_state_enum NOT NULL DEFAULT 'IDLE',
    magic_number BIGINT NOT NULL UNIQUE,

    -- Capital & Risk Parameters
    allocated_capital NUMERIC(18, 6) NOT NULL CHECK (allocated_capital > 0),
    lot_tier lot_tier_enum NOT NULL DEFAULT 'MICRO',
    risk_per_trade_pct NUMERIC(5, 4) NOT NULL DEFAULT 0.0100 CHECK (risk_per_trade_pct > 0 AND risk_per_trade_pct <= 0.05),
    max_daily_drawdown_pct NUMERIC(5, 4) NOT NULL DEFAULT 0.0500 CHECK (max_daily_drawdown_pct > 0 AND max_daily_drawdown_pct <= 0.25),
    daily_realized_pnl NUMERIC(18, 6) NOT NULL DEFAULT 0,
    daily_pnl_reset_date DATE NOT NULL DEFAULT CURRENT_DATE,

    -- Execution & Guardrails
    target_pairs TEXT[] NOT NULL, -- validated at app layer against Big 8 major currencies
    sl_pips NUMERIC(8, 2) NOT NULL DEFAULT 25.0,
    tp_pips NUMERIC(8, 2) NOT NULL DEFAULT 50.0,
    trailing_stop_pips NUMERIC(8, 2) DEFAULT 15.0,
    breakeven_trigger_pips NUMERIC(8, 2) DEFAULT 15.0,
    max_spread_pips NUMERIC(6, 2) NOT NULL DEFAULT 2.5,
    news_blackout_minutes INT NOT NULL DEFAULT 30 CHECK (news_blackout_minutes >= 0),
    session_start_utc SMALLINT NOT NULL DEFAULT 7 CHECK (session_start_utc BETWEEN 0 AND 23),
    session_end_utc SMALLINT NOT NULL DEFAULT 20 CHECK (session_end_utc BETWEEN 0 AND 23),
    sentiment_mode sentiment_mode_enum NOT NULL DEFAULT 'FOLLOW_MAJORITY',

    broker_name TEXT NOT NULL DEFAULT 'paper',
    last_state_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_bots_user_status ON bot_instances (user_id, status);

-- ============================================================================
-- 4. TRADES / POSITIONS
-- ============================================================================
CREATE TYPE trade_side_enum AS ENUM ('BUY', 'SELL');
CREATE TYPE trade_status_enum AS ENUM ('PENDING', 'OPEN', 'CLOSED', 'REJECTED', 'CANCELLED');

CREATE TABLE trades (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    bot_id UUID NOT NULL REFERENCES bot_instances(id) ON DELETE RESTRICT,
    magic_number BIGINT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    broker_order_id TEXT UNIQUE,

    symbol VARCHAR(7) NOT NULL, -- e.g. EUR/USD
    side trade_side_enum NOT NULL,
    status trade_status_enum NOT NULL DEFAULT 'PENDING',
    lot_size NUMERIC(10, 4) NOT NULL CHECK (lot_size > 0),
    margin_locked NUMERIC(18, 6) NOT NULL DEFAULT 0,

    entry_price NUMERIC(14, 6),
    exit_price NUMERIC(14, 6),
    stop_loss NUMERIC(14, 6) NOT NULL,
    take_profit NUMERIC(14, 6) NOT NULL,
    breakeven_applied BOOLEAN NOT NULL DEFAULT FALSE,
    spread_pips_at_entry NUMERIC(6, 2),

    realized_pnl NUMERIC(18, 6) NOT NULL DEFAULT 0,
    close_reason TEXT, -- SL_HIT, TP_HIT, TRAILING_STOP, REVERSAL, EMERGENCY_CLOSE, RISK_LIMIT
    opened_at TIMESTAMPTZ,
    closed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_trades_bot_status ON trades (bot_id, status);
CREATE INDEX idx_trades_magic ON trades (magic_number);

-- ============================================================================
-- 5. IMMUTABLE DECISION AUDIT LOGS
-- ============================================================================
CREATE TABLE decision_audit_logs (
    id BIGSERIAL PRIMARY KEY,
    bot_id UUID NOT NULL REFERENCES bot_instances(id) ON DELETE CASCADE,
    symbol VARCHAR(7) NOT NULL,
    bot_state bot_state_enum NOT NULL,
    decision TEXT NOT NULL, -- BUY, SELL, HOLD_NEUTRAL, BLOCKED_NEWS, BLOCKED_SPREAD, BLOCKED_SESSION, BLOCKED_MARGIN, BLOCKED_DRAWDOWN
    reason TEXT NOT NULL,
    indicators_snapshot JSONB NOT NULL, -- EMA, ADX, RSI, ATR, strength ranks, S/R levels, sentiment, spread
    trade_id UUID REFERENCES trades(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_audit_bot_time ON decision_audit_logs (bot_id, created_at DESC);

-- ============================================================================
-- 6. FUNDAMENTALS & SENTIMENT DATA
-- ============================================================================
CREATE TYPE event_impact_enum AS ENUM ('LOW', 'MEDIUM', 'HIGH');

CREATE TABLE economic_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    external_id TEXT UNIQUE,
    currency CHAR(3) NOT NULL,
    title TEXT NOT NULL, -- e.g. Non-Farm Employment Change (NFP)
    impact event_impact_enum NOT NULL,
    scheduled_at_utc TIMESTAMPTZ NOT NULL,
    forecast TEXT,
    previous TEXT,
    actual TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_econ_events_window ON economic_events (scheduled_at_utc, impact, currency);

CREATE TABLE market_sentiment_snapshots (
    id BIGSERIAL PRIMARY KEY,
    symbol VARCHAR(7) NOT NULL,
    source TEXT NOT NULL, -- oanda_position_book, ig_client_sentiment, myfxbook, news_llm
    long_pct NUMERIC(5, 2) NOT NULL CHECK (long_pct BETWEEN 0 AND 100),
    short_pct NUMERIC(5, 2) NOT NULL CHECK (short_pct BETWEEN 0 AND 100),
    news_polarity NUMERIC(4, 3), -- -1.000 (bearish shock) to +1.000 (bullish shock)
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_sentiment_symbol_time ON market_sentiment_snapshots (symbol, captured_at DESC);

-- ============================================================================
-- 7. MARKET OHLC CANDLES (Optionally convert to TimescaleDB hypertable)
-- ============================================================================
CREATE TABLE market_candles (
    symbol VARCHAR(7) NOT NULL,
    timeframe VARCHAR(10) NOT NULL, -- M15, H1, H4, D1
    open_time TIMESTAMPTZ NOT NULL,
    open_price NUMERIC(14, 6) NOT NULL,
    high_price NUMERIC(14, 6) NOT NULL,
    low_price NUMERIC(14, 6) NOT NULL,
    close_price NUMERIC(14, 6) NOT NULL,
    volume NUMERIC(18, 4) NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, timeframe, open_time)
);
