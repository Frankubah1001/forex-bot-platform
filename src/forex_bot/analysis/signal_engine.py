from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from forex_bot.analysis.currency_strength import CurrencyStrengthMeter
from forex_bot.analysis.sentiment import SentimentAnalyzer
from forex_bot.analysis.support_resistance import SupportResistanceDetector
from forex_bot.analysis.technicals import analyze_technicals
from forex_bot.shared.models import (
    BotConfig,
    Candle,
    DecisionType,
    SentimentSnapshot,
    TradeSide,
    TrendState,
    pip_size,
)


@dataclass(frozen=True)
class SignalResult:
    decision: DecisionType
    side: TradeSide | None
    reason: str
    indicators_snapshot: dict[str, Any]


class SignalEngine:
    """Combines Technical Trend, Currency Strength, Support/Resistance, and Sentiment."""

    def __init__(
        self,
        sr_proximity_pips: float = 25.0,
        require_sr_confirmation: bool = False,
        require_strength_confirmation: bool = True,
        require_sentiment_confirmation: bool = True,
    ) -> None:
        self.sr_detector = SupportResistanceDetector()
        self.strength_meter = CurrencyStrengthMeter()
        self.sr_proximity_pips = sr_proximity_pips
        self.require_sr_confirmation = require_sr_confirmation
        self.require_strength_confirmation = require_strength_confirmation
        self.require_sentiment_confirmation = require_sentiment_confirmation

    def evaluate(
        self,
        symbol: str,
        config: BotConfig,
        candles_by_pair: dict[str, list[Candle]],
        sentiment: SentimentSnapshot | None,
        spread_pips: float,
    ) -> SignalResult:
        candles = candles_by_pair.get(symbol, [])
        tech = analyze_technicals(
            candles,
            adx_trend_threshold=config.adx_trend_threshold,
            adx_neutral_threshold=config.adx_neutral_threshold,
        )
        strength_scores = self.strength_meter.compute_scores(candles_by_pair)
        strength_bias = self.strength_meter.pair_bias(symbol, strength_scores)

        supports, resistances = self.sr_detector.detect(candles)
        near_sup = self.sr_detector.nearest_support(tech.price, supports)
        near_res = self.sr_detector.nearest_resistance(tech.price, resistances)

        sentiment_analyzer = SentimentAnalyzer(
            mode=config.sentiment_mode,
            threshold_pct=config.sentiment_threshold_pct,
        )
        sent_verdict = sentiment_analyzer.evaluate(sentiment)

        p_size = pip_size(symbol)
        dist_sup_pips = round((tech.price - near_sup.price) / p_size, 2) if near_sup else None
        dist_res_pips = round((near_res.price - tech.price) / p_size, 2) if near_res else None

        snapshot: dict[str, Any] = {
            "price": tech.price,
            "ema_fast": tech.ema_fast,
            "ema_slow": tech.ema_slow,
            "adx": tech.adx,
            "rsi": tech.rsi,
            "atr": tech.atr,
            "trend_state": tech.trend_state.value,
            "currency_strength": strength_scores,
            "strength_bias": strength_bias.value if strength_bias else None,
            "nearest_support": near_sup.price if near_sup else None,
            "dist_support_pips": dist_sup_pips,
            "nearest_resistance": near_res.price if near_res else None,
            "dist_resistance_pips": dist_res_pips,
            "sentiment_bias": sent_verdict.bias.value if sent_verdict.bias else None,
            "sentiment_reason": sent_verdict.reason,
            "news_polarity": sentiment.news_polarity if sentiment else 0.0,
            "sentiment_source": sentiment.source if sentiment else None,
            "spread_pips": spread_pips,
        }

        if tech.trend_state == TrendState.SIDEWAYS:
            return SignalResult(
                decision=DecisionType.HOLD_NEUTRAL,
                side=None,
                reason=f"Market sideways/neutral (ADX={tech.adx} < {config.adx_trend_threshold}); holding.",
                indicators_snapshot=snapshot,
            )

        if sent_verdict.news_shock_blocked:
            return SignalResult(
                decision=DecisionType.SKIP_NO_SIGNAL,
                side=None,
                reason=sent_verdict.reason,
                indicators_snapshot=snapshot,
            )

        desired_side = TradeSide.BUY if tech.trend_state == TrendState.UPTREND else TradeSide.SELL

        if self.require_strength_confirmation and strength_bias != desired_side:
            return SignalResult(
                decision=DecisionType.SKIP_NO_SIGNAL,
                side=None,
                reason=f"Currency strength ({strength_bias}) does not confirm {desired_side.value}.",
                indicators_snapshot=snapshot,
            )

        has_live_retail_ratio = (
            sentiment is not None
            and not (sentiment.long_pct == 50.0 and sentiment.short_pct == 50.0)
        )
        if self.require_sentiment_confirmation and has_live_retail_ratio and sent_verdict.bias != desired_side:
            return SignalResult(
                decision=DecisionType.SKIP_NO_SIGNAL,
                side=None,
                reason=f"Sentiment ({sent_verdict.bias}) does not confirm {desired_side.value}.",
                indicators_snapshot=snapshot,
            )
        if sentiment is not None and not has_live_retail_ratio:
            # When only live RSS/API news polarity is available (no retail position book),
            # block if live news strongly contradicts the technical trend.
            if desired_side == TradeSide.BUY and sentiment.news_polarity <= -0.35:
                return SignalResult(
                    decision=DecisionType.SKIP_NO_SIGNAL,
                    side=None,
                    reason=f"Live news sentiment ({sentiment.news_polarity:+.2f}) contradicts BUY signal.",
                    indicators_snapshot=snapshot,
                )
            if desired_side == TradeSide.SELL and sentiment.news_polarity >= 0.35:
                return SignalResult(
                    decision=DecisionType.SKIP_NO_SIGNAL,
                    side=None,
                    reason=f"Live news sentiment ({sentiment.news_polarity:+.2f}) contradicts SELL signal.",
                    indicators_snapshot=snapshot,
                )

        if self.require_sr_confirmation:
            if desired_side == TradeSide.BUY and (dist_sup_pips is None or dist_sup_pips > self.sr_proximity_pips):
                return SignalResult(
                    decision=DecisionType.SKIP_NO_SIGNAL,
                    side=None,
                    reason=f"Price not near verified support floor (dist={dist_sup_pips} pips).",
                    indicators_snapshot=snapshot,
                )
            if desired_side == TradeSide.SELL and (dist_res_pips is None or dist_res_pips > self.sr_proximity_pips):
                return SignalResult(
                    decision=DecisionType.SKIP_NO_SIGNAL,
                    side=None,
                    reason=f"Price not near verified resistance ceiling (dist={dist_res_pips} pips).",
                    indicators_snapshot=snapshot,
                )

        return SignalResult(
            decision=DecisionType.BUY if desired_side == TradeSide.BUY else DecisionType.SELL,
            side=desired_side,
            reason=(
                f"{desired_side.value} confluence confirmed: {tech.trend_state.value} "
                f"(ADX={tech.adx}), strength={strength_bias}, sentiment={sent_verdict.bias}."
            ),
            indicators_snapshot=snapshot,
        )
