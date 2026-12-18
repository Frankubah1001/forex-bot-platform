"""FastAPI Platform API for User Registration, KYC, Wallets, Bot Prompting, and Control Actions.

Run locally after installing optional API dependencies:
    pip install -e '.[api]'
    uvicorn forex_bot.api.app:app --reload
"""

from __future__ import annotations

from decimal import Decimal
import uuid

try:
    from fastapi import FastAPI, HTTPException
    from pydantic import BaseModel, Field
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "FastAPI is not installed. Install optional API dependencies with: pip install -e '.[api]'"
    ) from exc

from forex_bot.core.engine import TradingEngine
from forex_bot.core.prompt_parser import BotPromptInterpreter
from forex_bot.execution.paper_adapter import PaperBrokerAdapter
from forex_bot.ingestion.live_hub import LiveDataHub
from forex_bot.shared.models import BotConfig, BotState, LotTier, PriceTick, SentimentMode
from forex_bot.users.service import (
    AuthenticationError,
    KycRequiredError,
    RegistrationError,
    UserAuthKycService,
)
from forex_bot.wallet.ledger import InsufficientFundsError, WalletLedgerService

app = FastAPI(title="Forex Bot Platform API", version="0.2.0")

wallet_service = WalletLedgerService()
auth_service = UserAuthKycService(wallet_service)
paper_broker = PaperBrokerAdapter()
prompt_interpreter = BotPromptInterpreter()
live_hub = LiveDataHub()
engines: dict[str, TradingEngine] = {}


class RegisterRequest(BaseModel):
    email: str
    full_name: str
    password: str
    accept_risk_disclosure: bool = True


class LoginRequest(BaseModel):
    email: str
    password: str


class KycSubmitRequest(BaseModel):
    user_id: str
    document_type: str
    document_number: str
    country: str
    date_of_birth: str
    residential_address: str


class DepositRequest(BaseModel):
    user_id: str
    amount: Decimal = Field(gt=0)
    reference_id: str
    idempotency_key: str


class CreateBotRequest(BaseModel):
    user_id: str
    wallet_id: str
    allocated_capital: Decimal = Field(gt=0)
    target_pairs: list[str]
    lot_tier: LotTier = LotTier.MICRO
    risk_per_trade_pct: float = 0.01
    max_daily_drawdown_pct: float = 0.05
    sl_pips: float = 25.0
    tp_pips: float = 50.0
    max_spread_pips: float = 2.5
    news_blackout_minutes: int = 30
    sentiment_mode: SentimentMode = SentimentMode.FOLLOW_MAJORITY


class PromptBotRequest(BaseModel):
    user_id: str
    prompt: str
    allocate_amount: Decimal | None = None


@app.post("/auth/register")
def register_user(req: RegisterRequest):
    try:
        user, wallet, token = auth_service.register(
            email=req.email,
            full_name=req.full_name,
            password=req.password,
            accept_risk_disclosure=req.accept_risk_disclosure,
        )
    except RegistrationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "token": token,
        "user": UserAuthKycService.serialize_user(user),
        "wallet_id": wallet.wallet_id,
    }


@app.post("/auth/login")
def login_user(req: LoginRequest):
    try:
        user, token = auth_service.login(email=req.email, password=req.password)
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return {"token": token, "user": UserAuthKycService.serialize_user(user)}


@app.post("/kyc/submit")
def submit_kyc(req: KycSubmitRequest):
    try:
        user = auth_service.submit_kyc(
            user_id=req.user_id,
            document_type=req.document_type,
            document_number=req.document_number,
            country=req.country,
            date_of_birth=req.date_of_birth,
            residential_address=req.residential_address,
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"user": UserAuthKycService.serialize_user(user)}


@app.post("/wallets/{user_id}")
def create_wallet(user_id: str):
    w = wallet_service.create_wallet(user_id=user_id)
    return {"wallet_id": w.wallet_id, "total_balance": str(w.total_balance)}


@app.post("/wallets/{wallet_id}/deposit")
def deposit_funds(wallet_id: str, req: DepositRequest):
    try:
        if req.user_id in auth_service._users_by_id:
            auth_service.require_kyc_verified(req.user_id)
        entry = wallet_service.deposit(wallet_id, req.amount, req.reference_id, req.idempotency_key)
    except KycRequiredError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    wallet = wallet_service.get_wallet(wallet_id)
    return {
        "idempotent_replay": entry is None,
        "total_balance": str(wallet.total_balance),
        "available_for_withdrawal": str(wallet.available_for_withdrawal),
    }


@app.post("/bots")
def create_bot(req: CreateBotRequest):
    bot_id = str(uuid.uuid4())
    try:
        if req.user_id in auth_service._users_by_id:
            auth_service.require_kyc_verified(req.user_id)
        wallet_service.allocate_to_bot(req.wallet_id, bot_id, req.allocated_capital, f"alloc:{bot_id}")
        config = BotConfig(
            bot_id=bot_id,
            user_id=req.user_id,
            wallet_id=req.wallet_id,
            magic_number=abs(hash(bot_id)) % 10**8,
            allocated_capital=req.allocated_capital,
            target_pairs=req.target_pairs,
            lot_tier=req.lot_tier,
            risk_per_trade_pct=req.risk_per_trade_pct,
            max_daily_drawdown_pct=req.max_daily_drawdown_pct,
            sl_pips=req.sl_pips,
            tp_pips=req.tp_pips,
            max_spread_pips=req.max_spread_pips,
            news_blackout_minutes=req.news_blackout_minutes,
            sentiment_mode=req.sentiment_mode,
        )
    except KycRequiredError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, InsufficientFundsError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    engine = TradingEngine(config=config, broker=paper_broker, wallet_service=wallet_service)
    engines[bot_id] = engine
    return {"bot_id": bot_id, "status": engine.state.value, "magic_number": config.magic_number}


@app.post("/bots/{bot_id}/prompt")
def prompt_bot(bot_id: str, req: PromptBotRequest):
    engine = engines.get(bot_id)
    if not engine:
        raise HTTPException(status_code=404, detail="Bot not found.")
    try:
        if req.user_id in auth_service._users_by_id:
            auth_service.require_kyc_verified(req.user_id)
        parsed = prompt_interpreter.parse(req.prompt)
        alloc = req.allocate_amount or parsed.allocate_amount
        if parsed.action == "START_TRADING":
            if alloc and alloc > 0:
                wallet_service.allocate_to_bot(
                    engine.config.wallet_id, bot_id, alloc, f"prompt-alloc:{uuid.uuid4().hex[:8]}"
                )
                wallet = wallet_service.get_wallet(engine.config.wallet_id)
                engine.config.allocated_capital = wallet.allocated_capital
                engine.drawdown_guard.sync_capital(wallet.allocated_capital)
            if parsed.target_pairs:
                engine.config.target_pairs = parsed.target_pairs
            if parsed.lot_tier:
                engine.config.lot_tier = parsed.lot_tier
            if parsed.risk_per_trade_pct:
                engine.config.risk_per_trade_pct = parsed.risk_per_trade_pct
            if parsed.max_daily_drawdown_pct:
                engine.config.max_daily_drawdown_pct = parsed.max_daily_drawdown_pct
                engine.drawdown_guard.max_daily_drawdown_pct = parsed.max_daily_drawdown_pct
            if parsed.sl_pips:
                engine.config.sl_pips = parsed.sl_pips
            if parsed.tp_pips:
                engine.config.tp_pips = parsed.tp_pips
            if parsed.sentiment_mode:
                engine.config.sentiment_mode = parsed.sentiment_mode
            if engine.state == BotState.IDLE:
                engine.start()
            elif engine.state == BotState.PAUSED_GRACEFUL:
                engine.resume()
        elif parsed.action == "PAUSE":
            engine.graceful_pause()
    except KycRequiredError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, InsufficientFundsError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"bot_id": bot_id, "action": parsed.action, "status": engine.state.value}


@app.post("/bots/{bot_id}/start")
def start_bot(bot_id: str):
    engine = engines.get(bot_id)
    if not engine:
        raise HTTPException(status_code=404, detail="Bot not found.")
    engine.start()
    return {"bot_id": bot_id, "status": engine.state.value}


@app.post("/bots/{bot_id}/pause")
def pause_bot(bot_id: str):
    engine = engines.get(bot_id)
    if not engine:
        raise HTTPException(status_code=404, detail="Bot not found.")
    engine.graceful_pause()
    return {"bot_id": bot_id, "status": engine.state.value}


@app.post("/bots/{bot_id}/emergency-stop")
def emergency_stop_bot(bot_id: str, market_prices: dict[str, tuple[float, float]]):
    engine = engines.get(bot_id)
    if not engine:
        raise HTTPException(status_code=404, detail="Bot not found.")
    ticks = {sym: PriceTick(symbol=sym, bid=b, ask=a) for sym, (b, a) in market_prices.items()}
    closed = engine.emergency_stop(ticks)
    return {"bot_id": bot_id, "status": engine.state.value, "closed_positions": len(closed)}


@app.get("/feeds/status")
def get_feeds_status():
    return live_hub.get_status_payload()


@app.post("/feeds/refresh")
def refresh_feeds(force: bool = False):
    result = live_hub.poll_due_feeds(force=force)
    return {"poll_result": result, "live_feeds": live_hub.get_status_payload()}


@app.get("/bots/{bot_id}/audit-logs")
def get_audit_logs(bot_id: str, limit: int = 50):
    engine = engines.get(bot_id)
    if not engine:
        raise HTTPException(status_code=404, detail="Bot not found.")
    return [
        {
            "timestamp": r.timestamp.isoformat(),
            "symbol": r.symbol,
            "state": r.bot_state.value,
            "decision": r.decision.value,
            "reason": r.reason,
            "trade_id": r.trade_id,
            "indicators": r.indicators_snapshot,
        }
        for r in engine.audit_logger.latest(limit)
    ]
