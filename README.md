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
- **User Registration, Auth, KYC & Bot Prompting (`users/`, `core/prompt_parser.py`, `web/`)**:
  - Multi-user registration and password authentication with `HttpOnly` session cookies + Bearer tokens and zero-dependency SQLite persistence (`data/platform.db`).
  - KYC identity verification workflow (`UNVERIFIED` -> `VERIFIED`) enforced before wallet funding or trading.
  - Natural-language **Prompt Bot to Trade** console allowing users to allocate wallet funds (exact USD, percentage, or full available balance), choose Big 8 major pairs, set risk/SL/TP/sentiment guardrails, and launch/pause/stop their personal bot.
- **Broker Execution & Resilience (`execution/`)**:
  - `BrokerAdapter` abstraction with `PaperBrokerAdapter`, `OandaBrokerAdapter` template, `magic_number` isolation, idempotency keys, and exponential-backoff `RetryExecutor` with dead-letter logging.
- **Database & Infra (`infra/`)**:
  - PostgreSQL / TimescaleDB migrations (`infra/migrations/001_initial_schema.sql`, `infra/migrations/002_auth_kyc_prompts.sql`) and `infra/docker-compose.yml`.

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
