from __future__ import annotations

from dataclasses import dataclass

from forex_bot.shared.models import SentimentMode, SentimentSnapshot, TradeSide


@dataclass(frozen=True)
class SentimentVerdict:
    bias: TradeSide | None
    news_shock_blocked: bool
    reason: str


class SentimentAnalyzer:
    """Evaluates retail buy/sell ratios and breaking-news sentiment polarity."""

    def __init__(
        self,
        mode: SentimentMode = SentimentMode.FOLLOW_MAJORITY,
        threshold_pct: float = 65.0,
        news_shock_threshold: float = 0.65,
    ) -> None:
        self.mode = mode
        self.threshold_pct = threshold_pct
        self.news_shock_threshold = news_shock_threshold

    def evaluate(self, snapshot: SentimentSnapshot | None) -> SentimentVerdict:
        if snapshot is None:
            return SentimentVerdict(bias=None, news_shock_blocked=False, reason="No sentiment snapshot available.")

        bias: TradeSide | None = None
        if snapshot.long_pct >= self.threshold_pct:
            bias = TradeSide.BUY if self.mode == SentimentMode.FOLLOW_MAJORITY else TradeSide.SELL
        elif snapshot.short_pct >= self.threshold_pct:
            bias = TradeSide.SELL if self.mode == SentimentMode.FOLLOW_MAJORITY else TradeSide.BUY

        # Check whether breaking geopolitical/macro news strongly contradicts directional bias
        if bias == TradeSide.BUY and snapshot.news_polarity <= -self.news_shock_threshold:
            return SentimentVerdict(
                bias=None,
                news_shock_blocked=True,
                reason=f"Bearish breaking-news shock ({snapshot.news_polarity:.2f}) overrides bullish retail ratio.",
            )
        if bias == TradeSide.SELL and snapshot.news_polarity >= self.news_shock_threshold:
            return SentimentVerdict(
                bias=None,
                news_shock_blocked=True,
                reason=f"Bullish breaking-news shock ({snapshot.news_polarity:.2f}) overrides bearish retail ratio.",
            )

        # Also block on extreme news shock when only live news polarity is available (no retail ratio)
        if bias is None and abs(snapshot.news_polarity) >= self.news_shock_threshold:
            return SentimentVerdict(
                bias=None,
                news_shock_blocked=True,
                reason=f"Extreme breaking-news shock ({snapshot.news_polarity:+.2f}) blocks new entries.",
            )

        if bias is None:
            return SentimentVerdict(
                bias=None,
                news_shock_blocked=False,
                reason=f"Neutral sentiment ({snapshot.long_pct:.1f}% long / {snapshot.short_pct:.1f}% short).",
            )

        return SentimentVerdict(
            bias=bias,
            news_shock_blocked=False,
            reason=(
                f"{self.mode.value} sentiment favors {bias.value} "
                f"({snapshot.long_pct:.1f}% long / {snapshot.short_pct:.1f}% short)."
            ),
        )
