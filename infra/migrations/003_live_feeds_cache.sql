-- 003_live_feeds_cache.sql
-- Local persistent cache tables for RSS headlines, JSON API sentiment feeds,
-- economic calendar safety blackouts, and per-source poll TTL state.

CREATE TABLE IF NOT EXISTS news_articles (
    article_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    provider_type TEXT NOT NULL, -- RSS, ALPHA_VANTAGE, FINNHUB
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    currencies TEXT[] NOT NULL DEFAULT '{}',
    pairs TEXT[] NOT NULL DEFAULT '{}',
    polarity NUMERIC(4, 3) NOT NULL DEFAULT 0.000,
    pair_polarities JSONB NOT NULL DEFAULT '{}'::jsonb,
    attribution TEXT NOT NULL DEFAULT '',
    published_at TIMESTAMPTZ NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_news_articles_published ON news_articles (published_at DESC);
CREATE INDEX IF NOT EXISTS idx_news_articles_source ON news_articles (source_id, published_at DESC);

CREATE TABLE IF NOT EXISTS feed_sync_state (
    feed_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL, -- RSS, JSON_API, CALENDAR, SPOT_RATES
    ttl_seconds INT NOT NULL CHECK (ttl_seconds >= 60),
    status TEXT NOT NULL DEFAULT 'IDLE',
    last_fetched_at TIMESTAMPTZ,
    items_count INT NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);
