from __future__ import annotations

from decimal import Decimal

from forex_bot.execution.base_broker import BrokerAdapter, BrokerError, OrderRequest, OrderResult
from forex_bot.shared.models import PriceTick, TradePosition


class OandaBrokerAdapter(BrokerAdapter):
    """Production template for OANDA v20 REST API integration.

    Configure with OANDA_API_TOKEN and OANDA_ACCOUNT_ID from environment variables.
    Pass `clientExtensions={"id": request.idempotency_key, "tag": str(request.magic_number)}`
    on order creation so this bot strictly isolates its own trades from manual orders.
    """

    def __init__(self, api_token: str, account_id: str, practice: bool = True) -> None:
        self.api_token = api_token
        self.account_id = account_id
        self.base_url = (
            "https://api-fxpractice.oanda.com/v3" if practice else "https://api-fxtrade.oanda.com/v3"
        )

    @staticmethod
    def to_oanda_instrument(symbol: str) -> str:
        return symbol.replace("/", "_")

    def place_order(self, request: OrderRequest) -> OrderResult:
        raise BrokerError(
            "OandaBrokerAdapter is a live template. Install optional '[broker]' deps (httpx) "
            "and implement POST /accounts/{account_id}/orders.",
            retryable=False,
        )

    def modify_stop_loss(self, broker_order_id: str, new_stop_loss: float, is_breakeven: bool = False) -> None:
        raise BrokerError("Implement PUT /accounts/{account_id}/trades/{trade_id}/orders.", retryable=False)

    def close_position(self, broker_order_id: str, tick: PriceTick, reason: str) -> TradePosition:
        raise BrokerError("Implement PUT /accounts/{account_id}/trades/{trade_id}/close.", retryable=False)

    def list_open_positions(self, magic_number: int) -> list[TradePosition]:
        raise BrokerError(
            "Implement GET /accounts/{account_id}/openTrades and filter by clientExtensions.tag == str(magic_number).",
            retryable=False,
        )

    def compute_floating_pnl(self, position: TradePosition, tick: PriceTick) -> Decimal:
        raise BrokerError("Fetch unrealizedPL from OANDA openTrades endpoint.", retryable=False)

    def health_check(self) -> bool:
        return bool(self.api_token and self.account_id)
