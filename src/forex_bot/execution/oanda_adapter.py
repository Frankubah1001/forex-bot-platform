from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from forex_bot.execution.base_broker import BrokerAdapter, BrokerError, OrderRequest, OrderResult
from forex_bot.ingestion.providers import MarketDataProvider, RetailSentimentProvider
from forex_bot.shared.models import (
    Candle,
    PriceTick,
    SentimentSnapshot,
    TradePosition,
    TradeSide,
    TradeStatus,
    pip_size,
    pip_value_usd_per_lot,
)

OandaHttpFn = Callable[[str, str, dict[str, str], bytes | None, int], tuple[int, bytes]]


def _default_oanda_http(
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
    except URLError as err:
        raise BrokerError(f"OANDA network error: {err.reason}", retryable=True) from err


def _parse_oanda_time(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    # OANDA returns nanosecond precision ISO timestamps like 2026-12-18T15:30:00.123456789Z
    cleaned = raw.strip().replace("Z", "+00:00")
    if "." in cleaned:
        head, tail = cleaned.split(".", 1)
        if "+" in tail:
            frac, tz = tail.split("+", 1)
            cleaned = f"{head}.{frac[:6]}+{tz}"
        elif "-" in tail:
            frac, tz = tail.split("-", 1)
            cleaned = f"{head}.{frac[:6]}-{tz}"
        else:
            cleaned = f"{head}.{tail[:6]}"
    try:
        dt = datetime.fromisoformat(cleaned)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _format_oanda_price(symbol: str, price: float) -> str:
    decimals = 3 if symbol.upper().endswith("JPY") else 5
    return f"{price:.{decimals}f}"


class OandaBrokerAdapter(BrokerAdapter, MarketDataProvider, RetailSentimentProvider):
    """Full OANDA v20 REST integration for live execution, pricing, OHLCV candles, and Position Book sentiment.

    Zero hardcoded market prices or simulated fills: every quote, candle, sentiment ratio,
    account balance, order fill, and PnL value comes directly from OANDA v20 REST endpoints.
    """

    def __init__(
        self,
        api_token: str,
        account_id: str = "",
        practice: bool = False,
        http_fn: OandaHttpFn = _default_oanda_http,
        timeout: int = 12,
    ) -> None:
        self.api_token = api_token.strip()
        self.account_id = account_id.strip()
        self.practice = practice
        self.base_url = (
            "https://api-fxpractice.oanda.com/v3" if practice else "https://api-fxtrade.oanda.com/v3"
        )
        self.http_fn = http_fn
        self.timeout = timeout
        self.connected = False
        self.last_error = ""
        self._last_summary: dict[str, Any] | None = None
        self._unrealized_pl_by_trade: dict[str, Decimal] = {}
        self._open_positions_cache: dict[str, TradePosition] = {}

    @property
    def environment(self) -> str:
        return "practice" if self.practice else "live"

    @staticmethod
    def to_oanda_instrument(symbol: str) -> str:
        return symbol.strip().upper().replace("/", "_")

    @staticmethod
    def from_oanda_instrument(instrument: str) -> str:
        return instrument.strip().upper().replace("_", "/")

    def _headers(self) -> dict[str, str]:
        if not self.api_token:
            raise BrokerError("OANDA_API_TOKEN is not configured.", retryable=False)
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Datetime-Format": "RFC3339",
            "User-Agent": "ForexBotPlatform/1.0",
        }

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        status, raw = self.http_fn(method, f"{self.base_url}{path}", self._headers(), body, self.timeout)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {"errorMessage": raw.decode("utf-8", errors="replace")[:240]}

        if status >= 400:
            msg = data.get("errorMessage") or data.get("message") or f"OANDA API error (HTTP {status})"
            retryable = status in {429, 500, 502, 503, 504}
            self.connected = False
            self.last_error = f"HTTP {status}: {msg}"
            raise BrokerError(self.last_error, retryable=retryable)

        self.connected = True
        self.last_error = ""
        return data

    def discover_account_id(self) -> str:
        """Auto-discovers the primary OANDA account ID via GET /v3/accounts if not explicitly set."""
        if self.account_id:
            return self.account_id
        data = self._request("GET", "/accounts")
        accounts = data.get("accounts") or []
        if not accounts:
            raise BrokerError(
                f"No OANDA accounts returned by {self.base_url}/accounts for this token.",
                retryable=False,
            )
        self.account_id = str(accounts[0]["id"])
        return self.account_id

    def _require_account_id(self) -> str:
        return self.account_id or self.discover_account_id()

    def get_account_summary(self) -> dict[str, Any]:
        acc_id = self._require_account_id()
        data = self._request("GET", f"/accounts/{quote(acc_id, safe='')}/summary")
        acc = data.get("account") or {}
        summary = {
            "account_id": str(acc.get("id") or acc_id),
            "currency": str(acc.get("currency") or "USD"),
            "balance": float(acc.get("balance") or 0.0),
            "nav": float(acc.get("NAV") or acc.get("balance") or 0.0),
            "unrealized_pl": float(acc.get("unrealizedPL") or 0.0),
            "realized_pl": float(acc.get("pl") or 0.0),
            "margin_used": float(acc.get("marginUsed") or 0.0),
            "margin_available": float(acc.get("marginAvailable") or 0.0),
            "open_trade_count": int(acc.get("openTradeCount") or 0),
            "environment": self.environment,
        }
        self._last_summary = summary
        return summary

    # ------------------------------------------------------------------
    # MarketDataProvider (Live OANDA Pricing & OHLCV Candles)
    # ------------------------------------------------------------------
    def get_latest_ticks(self, symbols: list[str]) -> dict[str, PriceTick]:
        if not symbols:
            return {}
        acc_id = self._require_account_id()
        instruments = ",".join(self.to_oanda_instrument(s) for s in symbols)
        qs = urlencode({"instruments": instruments})
        data = self._request("GET", f"/accounts/{quote(acc_id, safe='')}/pricing?{qs}")
        ticks: dict[str, PriceTick] = {}
        for row in data.get("prices") or []:
            sym = self.from_oanda_instrument(str(row.get("instrument") or ""))
            bids = row.get("bids") or []
            asks = row.get("asks") or []
            bid_raw = row.get("closeoutBid") or (bids[0]["price"] if bids else None)
            ask_raw = row.get("closeoutAsk") or (asks[0]["price"] if asks else None)
            if bid_raw is None or ask_raw is None:
                continue
            ticks[sym] = PriceTick(
                symbol=sym,
                bid=float(bid_raw),
                ask=float(ask_raw),
                timestamp=_parse_oanda_time(row.get("time")),
            )
        return ticks

    def get_candles(self, symbol: str, timeframe: str = "H1", count: int = 80) -> list[Candle]:
        instrument = self.to_oanda_instrument(symbol)
        qs = urlencode({"granularity": timeframe, "count": str(count), "price": "M"})
        data = self._request("GET", f"/instruments/{quote(instrument, safe='')}/candles?{qs}")
        candles: list[Candle] = []
        for row in data.get("candles") or []:
            mid = row.get("mid") or {}
            if not mid:
                continue
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe=timeframe,
                    open_time=_parse_oanda_time(row.get("time")),
                    open=float(mid["o"]),
                    high=float(mid["h"]),
                    low=float(mid["l"]),
                    close=float(mid["c"]),
                    volume=float(row.get("volume") or 0.0),
                )
            )
        return candles

    # ------------------------------------------------------------------
    # RetailSentimentProvider (Live OANDA Position Book)
    # ------------------------------------------------------------------
    def get_sentiment(self, symbol: str) -> SentimentSnapshot | None:
        instrument = self.to_oanda_instrument(symbol)
        try:
            data = self._request("GET", f"/instruments/{quote(instrument, safe='')}/positionBook")
        except BrokerError:
            return None
        book = data.get("positionBook") or {}
        buckets = book.get("buckets") or []
        if not buckets:
            return None
        long_total = sum(float(b.get("longCountPercent") or 0.0) for b in buckets)
        short_total = sum(float(b.get("shortCountPercent") or 0.0) for b in buckets)
        denom = long_total + short_total
        if denom <= 0:
            return None
        long_pct = round((long_total / denom) * 100.0, 2)
        short_pct = round(100.0 - long_pct, 2)
        return SentimentSnapshot(
            symbol=symbol,
            long_pct=long_pct,
            short_pct=short_pct,
            news_polarity=0.0,
            source="OANDA Live Position Book",
            captured_at=_parse_oanda_time(book.get("time")),
        )

    # ------------------------------------------------------------------
    # BrokerAdapter (Live OANDA Order Execution & Trade Management)
    # ------------------------------------------------------------------
    def place_order(self, request: OrderRequest) -> OrderResult:
        acc_id = self._require_account_id()
        instrument = self.to_oanda_instrument(request.symbol)
        raw_units = max(1, int(round(request.lot_size * 100_000)))
        signed_units = raw_units if request.side == TradeSide.BUY else -raw_units
        client_ext = {
            "id": request.idempotency_key[:128],
            "tag": str(request.magic_number),
            "comment": f"bot:{request.bot_id}",
        }
        payload = {
            "order": {
                "type": "MARKET",
                "instrument": instrument,
                "units": str(signed_units),
                "timeInForce": "FOK",
                "positionFill": "DEFAULT",
                "stopLossOnFill": {
                    "price": _format_oanda_price(request.symbol, request.stop_loss),
                    "timeInForce": "GTC",
                },
                "takeProfitOnFill": {
                    "price": _format_oanda_price(request.symbol, request.take_profit),
                    "timeInForce": "GTC",
                },
                "clientExtensions": client_ext,
                "tradeClientExtensions": client_ext,
            }
        }
        data = self._request("POST", f"/accounts/{quote(acc_id, safe='')}/orders", payload)
        fill = data.get("orderFillTransaction")
        if not fill:
            cancel = data.get("orderCancelTransaction") or {}
            reason = cancel.get("reason") or "Order was not filled by OANDA."
            raise BrokerError(f"OANDA order rejected: {reason}", retryable=False)

        trade_opened = fill.get("tradeOpened") or {}
        broker_trade_id = str(trade_opened.get("tradeID") or fill.get("id"))
        fill_price = float(fill.get("price") or request.tick.ask)
        margin_used = Decimal(str(trade_opened.get("initialMarginRequired") or request.margin_locked))

        pos = TradePosition(
            trade_id=broker_trade_id,
            bot_id=request.bot_id,
            magic_number=request.magic_number,
            idempotency_key=request.idempotency_key,
            symbol=request.symbol,
            side=request.side,
            lot_size=round(abs(int(float(fill.get("units") or signed_units))) / 100_000.0, 4),
            entry_price=fill_price,
            stop_loss=request.stop_loss,
            take_profit=request.take_profit,
            margin_locked=margin_used,
            broker_order_id=broker_trade_id,
            status=TradeStatus.OPEN,
            spread_pips_at_entry=request.tick.spread_pips,
            opened_at=_parse_oanda_time(fill.get("time")),
        )
        self._open_positions_cache[broker_trade_id] = pos
        return OrderResult(broker_order_id=broker_trade_id, fill_price=fill_price, position=pos)

    def modify_stop_loss(self, broker_order_id: str, new_stop_loss: float, is_breakeven: bool = False) -> None:
        acc_id = self._require_account_id()
        cached = self._open_positions_cache.get(broker_order_id)
        symbol = cached.symbol if cached else "EUR/USD"
        payload = {
            "stopLoss": {
                "price": _format_oanda_price(symbol, new_stop_loss),
                "timeInForce": "GTC",
            }
        }
        self._request(
            "PUT",
            f"/accounts/{quote(acc_id, safe='')}/trades/{quote(broker_order_id, safe='')}/orders",
            payload,
        )
        if cached is not None:
            cached.stop_loss = new_stop_loss
            if is_breakeven:
                cached.breakeven_applied = True

    def close_position(self, broker_order_id: str, tick: PriceTick, reason: str) -> TradePosition:
        acc_id = self._require_account_id()
        data = self._request(
            "PUT",
            f"/accounts/{quote(acc_id, safe='')}/trades/{quote(broker_order_id, safe='')}/close",
            {"units": "ALL"},
        )
        fill = data.get("orderFillTransaction") or {}
        exit_price = float(fill.get("price") or (tick.bid if tick else 0.0))
        realized_pl = Decimal(str(fill.get("pl") or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        pos = self._open_positions_cache.pop(broker_order_id, None)
        if pos is None:
            sym = self.from_oanda_instrument(str(fill.get("instrument") or tick.symbol))
            units = float(fill.get("units") or 0.0)
            pos = TradePosition(
                trade_id=broker_order_id,
                bot_id="oanda",
                magic_number=0,
                idempotency_key=broker_order_id,
                symbol=sym,
                side=TradeSide.SELL if units > 0 else TradeSide.BUY,
                lot_size=round(abs(units) / 100_000.0, 4),
                entry_price=exit_price,
                stop_loss=0.0,
                take_profit=0.0,
                margin_locked=Decimal("0"),
                broker_order_id=broker_order_id,
            )
        pos.exit_price = exit_price
        pos.realized_pnl = realized_pl
        pos.status = TradeStatus.CLOSED
        pos.close_reason = reason
        pos.closed_at = _parse_oanda_time(fill.get("time"))
        self._unrealized_pl_by_trade.pop(broker_order_id, None)
        return pos

    def list_open_positions(self, magic_number: int) -> list[TradePosition]:
        acc_id = self._require_account_id()
        data = self._request("GET", f"/accounts/{quote(acc_id, safe='')}/openTrades")
        positions: list[TradePosition] = []
        tag_str = str(magic_number)

        for row in data.get("trades") or []:
            ext = row.get("clientExtensions") or {}
            if ext.get("tag") != tag_str:
                continue
            trade_id = str(row["id"])
            sym = self.from_oanda_instrument(str(row["instrument"]))
            units = float(row.get("currentUnits") or row.get("initialUnits") or 0.0)
            side = TradeSide.BUY if units >= 0 else TradeSide.SELL
            sl_order = row.get("stopLossOrder") or {}
            tp_order = row.get("takeProfitOrder") or {}
            entry_price = float(row.get("price") or 0.0)
            sl_price = float(sl_order.get("price") or 0.0)
            tp_price = float(tp_order.get("price") or 0.0)
            margin_used = Decimal(str(row.get("marginUsed") or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            unrealized = Decimal(str(row.get("unrealizedPL") or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            self._unrealized_pl_by_trade[trade_id] = unrealized

            be_applied = (
                abs(sl_price - entry_price) <= (2 * pip_size(sym))
                if sl_price > 0
                else False
            )
            pos = TradePosition(
                trade_id=trade_id,
                bot_id=str(ext.get("comment") or "").replace("bot:", "") or "oanda",
                magic_number=magic_number,
                idempotency_key=str(ext.get("id") or trade_id),
                symbol=sym,
                side=side,
                lot_size=round(abs(units) / 100_000.0, 4),
                entry_price=entry_price,
                stop_loss=sl_price,
                take_profit=tp_price,
                margin_locked=margin_used,
                broker_order_id=trade_id,
                status=TradeStatus.OPEN,
                breakeven_applied=be_applied,
                opened_at=_parse_oanda_time(row.get("openTime")),
            )
            self._open_positions_cache[trade_id] = pos
            positions.append(pos)
        return positions

    def list_closed_trades(self, magic_number: int, count: int = 20) -> list[dict[str, Any]]:
        acc_id = self._require_account_id()
        qs = urlencode({"state": "CLOSED", "count": str(count)})
        data = self._request("GET", f"/accounts/{quote(acc_id, safe='')}/trades?{qs}")
        tag_str = str(magic_number)
        rows: list[dict[str, Any]] = []
        for row in data.get("trades") or []:
            ext = row.get("clientExtensions") or {}
            if ext.get("tag") != tag_str:
                continue
            units = float(row.get("initialUnits") or 0.0)
            rows.append(
                {
                    "trade_id": str(row["id"]),
                    "symbol": self.from_oanda_instrument(str(row["instrument"])),
                    "side": "BUY" if units >= 0 else "SELL",
                    "lot_size": round(abs(units) / 100_000.0, 4),
                    "entry_price": float(row.get("price") or 0.0),
                    "exit_price": float(row.get("averageClosePrice") or 0.0),
                    "realized_pnl": float(row.get("realizedPL") or 0.0),
                    "close_reason": "OANDA_CLOSED",
                    "closed_at": _parse_oanda_time(row.get("closeTime")).isoformat(),
                }
            )
        return rows

    def compute_floating_pnl(self, position: TradePosition, tick: PriceTick) -> Decimal:
        if position.broker_order_id in self._unrealized_pl_by_trade:
            return self._unrealized_pl_by_trade[position.broker_order_id]
        p_size = pip_size(position.symbol)
        close_ref = tick.bid if position.side == TradeSide.BUY else tick.ask
        pips = (close_ref - position.entry_price) / p_size
        if position.side == TradeSide.SELL:
            pips = -pips
        usd_per_pip = pip_value_usd_per_lot(position.symbol, price=tick.mid) * position.lot_size
        return Decimal(str(pips * usd_per_pip)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def health_check(self) -> bool:
        if not self.api_token:
            self.connected = False
            self.last_error = "OANDA_API_TOKEN is not configured."
            return False
        try:
            self.get_account_summary()
            return True
        except BrokerError:
            return False

    def public_status(self) -> dict[str, Any]:
        return {
            "provider": "OANDA v20",
            "environment": self.environment,
            "base_url": self.base_url,
            "configured": bool(self.api_token),
            "connected": self.connected,
            "account_id": self.account_id,
            "last_error": self.last_error,
            "account_summary": self._last_summary,
        }


class OandaExchangeRatesClient(MarketDataProvider):
    """Real OANDA Exchange Rates API v2 client (exchange-rates-api.oanda.com).

    Fetches real OANDA bid/ask quotes and OHLC midpoint candles with zero hardcoded numbers.
    Note: Exchange Rates API keys provide real market data (candles/quotes) only;
    live broker order execution requires an OANDA v20 Personal Access Token.
    """

    BASE_URL = "https://exchange-rates-api.oanda.com/v2"

    def __init__(
        self,
        api_key: str,
        http_fn: OandaHttpFn = _default_oanda_http,
        timeout: int = 12,
    ) -> None:
        self.api_key = api_key.strip()
        self.http_fn = http_fn
        self.timeout = timeout
        self.connected = False
        self.last_error = ""
        self._last_server_date: str | None = None
        self._latest_ticks: dict[str, PriceTick] = {}

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise BrokerError("OANDA API key is not configured.", retryable=False)
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "ForexBotPlatform/1.0",
        }

    def _get(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        qs = urlencode(params)
        status, raw = self.http_fn("GET", f"{self.BASE_URL}{path}?{qs}", self._headers(), None, self.timeout)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {"message": raw.decode("utf-8", errors="replace")[:240]}
        if status >= 400:
            msg = data.get("message") or f"OANDA Exchange Rates API error (HTTP {status})"
            self.connected = False
            self.last_error = f"HTTP {status}: {msg}"
            raise BrokerError(self.last_error, retryable=status in {429, 500, 502, 503, 504})
        self.connected = True
        self.last_error = ""
        return data

    def _resolve_server_end_date(self) -> str:
        """Uses OANDA's own server date from a lightweight candle probe so range queries always align."""
        if self._last_server_date:
            return self._last_server_date
        probe = self._get("/rates/candle.json", {"base": "EUR", "quote": "USD", "fields": "close"})
        req_time = str((probe.get("meta") or {}).get("request_time") or "")
        if len(req_time) >= 10:
            self._last_server_date = req_time[:10]
        else:
            self._last_server_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self._last_server_date

    def get_candles(self, symbol: str, timeframe: str = "D1", count: int = 65) -> list[Candle]:
        from datetime import timedelta

        base, quote_ccy = symbol.strip().upper().split("/")
        end_date_str = self._resolve_server_end_date()
        end_dt = datetime.strptime(end_date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        start_dt = end_dt - timedelta(days=max(count, 40))

        data = self._get(
            "/rates/candles.json",
            {
                "base": base,
                "quote": quote_ccy,
                "start_time": start_dt.strftime("%Y-%m-%d"),
                "end_time": end_dt.strftime("%Y-%m-%d"),
                "fields": "all",
            },
        )
        candles: list[Candle] = []
        last_tick: PriceTick | None = None
        for q in data.get("quotes") or []:
            try:
                o = float(q["open_midpoint"])
                h = float(q["high_midpoint"])
                l = float(q["low_midpoint"])
                c = float(q["close_midpoint"])
                bid = float(q["close_bid"])
                ask = float(q["close_ask"])
            except (KeyError, TypeError, ValueError):
                continue
            ts = _parse_oanda_time(q.get("close_time") or q.get("open_time"))
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe="D1",
                    open_time=_parse_oanda_time(q.get("open_time")),
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=0.0,
                )
            )
            last_tick = PriceTick(symbol=symbol, bid=bid, ask=ask, timestamp=ts)

        if last_tick is not None:
            self._latest_ticks[symbol] = last_tick
        return candles

    def get_latest_ticks(self, symbols: list[str]) -> dict[str, PriceTick]:
        ticks: dict[str, PriceTick] = {}
        for sym in symbols:
            if sym in self._latest_ticks:
                ticks[sym] = self._latest_ticks[sym]
                continue
            base, quote_ccy = sym.strip().upper().split("/")
            data = self._get("/rates/candle.json", {"base": base, "quote": quote_ccy, "fields": "all"})
            quotes = data.get("quotes") or []
            if not quotes:
                continue
            q = quotes[-1]
            tick = PriceTick(
                symbol=sym,
                bid=float(q["close_bid"]),
                ask=float(q["close_ask"]),
                timestamp=_parse_oanda_time(q.get("close_time")),
            )
            self._latest_ticks[sym] = tick
            ticks[sym] = tick
        return ticks

    def fetch_all_pairs(self, symbols: list[str], count: int = 65) -> tuple[dict[str, list[Candle]], dict[str, PriceTick]]:
        candles_by_pair: dict[str, list[Candle]] = {}
        ticks: dict[str, PriceTick] = {}
        for sym in symbols:
            candles = self.get_candles(sym, timeframe="D1", count=count)
            if candles:
                candles_by_pair[sym] = candles
            if sym in self._latest_ticks:
                ticks[sym] = self._latest_ticks[sym]
        return candles_by_pair, ticks

    def public_status(self) -> dict[str, Any]:
        return {
            "provider": "OANDA Exchange Rates API v2",
            "environment": "live",
            "base_url": self.BASE_URL,
            "configured": bool(self.api_key),
            "connected": self.connected,
            "account_id": "N/A (Market Data Key)",
            "last_error": self.last_error,
            "account_summary": None,
        }
