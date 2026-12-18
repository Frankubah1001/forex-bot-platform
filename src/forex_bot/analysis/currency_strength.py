from __future__ import annotations

from collections import defaultdict

from forex_bot.shared.models import ALLOWED_MAJOR_CURRENCIES, Candle, TradeSide, split_pair


class CurrencyStrengthMeter:
    """Computes relative strength across the 8 major currencies (GBP, AUD, EUR, USD, CAD, JPY, CHF, NZD).

    Pairs a strong currency (buy) against a weak currency (sell) based on recent percentage returns.
    """

    def __init__(self, lookback_candles: int = 12, min_strength_spread: float = 0.001) -> None:
        self.lookback_candles = lookback_candles
        self.min_strength_spread = min_strength_spread

    def compute_scores(self, candles_by_pair: dict[str, list[Candle]]) -> dict[str, float]:
        totals: dict[str, list[float]] = defaultdict(list)

        for symbol, candles in candles_by_pair.items():
            if len(candles) < 2:
                continue
            base, quote = split_pair(symbol)
            if base not in ALLOWED_MAJOR_CURRENCIES or quote not in ALLOWED_MAJOR_CURRENCIES:
                continue
            start_idx = max(0, len(candles) - self.lookback_candles)
            start_price = candles[start_idx].close
            end_price = candles[-1].close
            if start_price <= 0:
                continue
            pct_change = (end_price - start_price) / start_price
            totals[base].append(pct_change)
            totals[quote].append(-pct_change)

        scores: dict[str, float] = {}
        for currency in ALLOWED_MAJOR_CURRENCIES:
            vals = totals.get(currency)
            scores[currency] = round(sum(vals) / len(vals), 6) if vals else 0.0
        return scores

    def pair_bias(self, symbol: str, scores: dict[str, float]) -> TradeSide | None:
        base, quote = split_pair(symbol)
        diff = scores.get(base, 0.0) - scores.get(quote, 0.0)
        if diff >= self.min_strength_spread:
            return TradeSide.BUY
        if diff <= -self.min_strength_spread:
            return TradeSide.SELL
        return None
