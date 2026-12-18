# Forex Bot Platform

Modular, production-oriented starter architecture for an automated multi-user Forex trading bot platform.

## Implemented Capabilities

- **Currency Universe Enforcement (`shared/models.py`)**: Strictly allows the 8 major currencies (`GBP, AUD, EUR, USD, CAD, JPY, CHF, NZD`) forming the Big 7 USD pairs and major crosses; rejects opaque/restricted currencies (e.g., `USD/CNY`).
- **Analysis Engine (`analysis/`)**:
  - Technical Indicators: EMA, SMA, ADX (trend vs. sideways/neutral classification), RSI, ATR.
  - Support & Resistance Detector: Clusters swing lows ("floors") and swing highs ("ceilings") requiring >= 2 verified touches.
  - Currency Strength Meter: Ranks strong vs. weak currencies across monitored pairs.
  - Retail & Breaking-News Sentiment Analyzer: Supports `FOLLOW_MAJORITY` and `CONTRARIAN` modes plus breaking-news shock overrides.
- **Production Risk Guardrails (`risk/`)**:
  - Trading session window filter (UTC), high-impact news blackout window (e.g., NFP/CPI +/- 30 min), max spread tolerance, and free margin/leverage check.
  - Dynamic risk-per-trade % position sizer clamped to `MICRO` / `MINI` / `STANDARD` tiers with broker-side SL/TP calculation.
  - Daily drawdown circuit breaker (`STOPPED_RISK_LIMIT`).
  - Open trade manager with automatic Break-Even shift and Trailing Stop tightening.
- **Finite State Machine & Engine (`core/`)**:
  - Explicit states: `IDLE`, `ACTIVE`, `PAUSED_GRACEFUL`, `PAUSED_NEWS`, `PAUSED_SESSION`, `STOPPED_RISK_LIMIT`, `EMERGENCY_CLOSING`, `ERROR_DISCONNECTED`.
  - Graceful Pause vs. Emergency Stop ("Panic Button").
  - Immutable decision audit logging and notification hooks.
- **Double-Entry Wallet Ledger (`wallet/ledger.py`)**:
  - Idempotent deposits, bot capital allocation/deallocation, margin locking/releasing, realized PnL settlement, and withdrawal lock (`available = total_balance - max(locked_margin, allocated_capital)`).
- **User Registration, Gmail Auth (SMTP OTP / Google OAuth), KYC & Bot Prompting (`users/`, `core/prompt_parser.py`, `web/`)**:
  - Multi-user registration and authentication via **Gmail SMTP OTP** (`smtp.gmail.com` STARTTLS/SSL), optional **Google Sign-In** (`GOOGLE_CLIENT_ID`), or email/password with `HttpOnly` session cookies + Bearer tokens and SQLite persistence (`data/platform.db`).
  - KYC identity verification workflow (`UNVERIFIED` -> `VERIFIED`) enforced before wallet funding or trading.
  - Natural-language **Prompt Bot to Trade** console allowing users to allocate wallet funds (exact USD, percentage, or full available balance), choose Big 8 major pairs, set risk/SL/TP/sentiment guardrails, and launch/pause/stop their personal bot.
- **Paystack Live Checkout & Webhooks (`payments/paystack.py`)**:
  - Real Paystack transaction initialization (`/transaction/initialize`), server-side verification (`/transaction/verify/{reference}`), HMAC-SHA512 webhook verification (`X-Paystack-Signature`) with idempotent double-entry wallet crediting, and strict `PAYSTACK_TRANSFERS_ENABLED` enforcement.
  - Configure keys locally via `.env` (see `.env.example`; `.env` is gitignored).
- **Broker Execution & Resilience (`execution/`)**:
  - `BrokerAdapter` abstraction with `PaperBrokerAdapter`, `OandaBrokerAdapter` template, `magic_number` isolation, idempotency keys, and exponential-backoff `RetryExecutor` with dead-letter logging.
- **Live Real-Time Market Intelligence (`ingestion/live_feeds.py`, `ingestion/live_hub.py`, `ingestion/sentiment_scorer.py`)**:
  - **Free Real-Time Forex RSS Feeds (No API key required, cached 2–5 min)**: Polls **FXStreet**, **Investing.com Forex**, **DailyFX (IG)**, **ActionForex** (with non-commercial attribution), **ING Think (FX)**, **Myfxbook News**, and **MarketPulse**, scoring pair-level headline sentiment strictly as a secondary confirmation & breaking-news shock filter.
  - **Free-Tier JSON APIs (Optional env vars or dashboard config)**: **Alpha Vantage** (`ALPHAVANTAGE_API_KEY`, pre-scored `NEWS_SENTIMENT`) and **Finnhub** (`FINNHUB_API_KEY`, Forex News + Economic Calendar).
  - **Cached Economic Calendar Safety Guard**: Polls the free weekly Forex Factory calendar (`faireconomy.media`) once every 4 hours into local SQLite (`economic_events_cache`) to pause trades (`PAUSED_NEWS`) ahead of high-impact releases (NFP, CPI, FOMC, ECB, BoE).
  - **Live Spot FX Reference Rates**: Anchors simulated ticks to live `open.er-api.com` USD spot rates (cached every 5 min).
- **Database & Infra (`infra/`)**:
  - PostgreSQL / TimescaleDB migrations (`001_initial_schema.sql`, `002_auth_kyc_prompts.sql`, `003_live_feeds_cache.sql`) and `infra/docker-compose.yml`.

## Quickstart

Run the automated test suite (zero external dependencies required):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Launch the interactive multi-user web platform (Register -> KYC -> Fund Wallet -> Prompt Bot to Trade):

```bash
PYTHONPATH=src python3 -m forex_bot.web.server
```

Then open `http://127.0.0.1:8765` in your browser (and `http://127.0.0.1:8765/schema` for the interactive Database Schema & ER Diagram Explorer).

Start PostgreSQL (TimescaleDB) + Redis locally:

```bash
cd infra && docker compose up -d
```

Optional: install FastAPI and run the control-plane API skeleton:

```bash
pip install -e '.[api]'
uvicorn forex_bot.api.app:app --reload
```
