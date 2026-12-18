from __future__ import annotations

from dataclasses import dataclass

from forex_bot.shared.models import Candle, pip_size


@dataclass(frozen=True)
class LevelZone:
    price: float
    touches: int
    kind: str  # "SUPPORT" or "RESISTANCE"


class SupportResistanceDetector:
    """Detects objective Support ("Floor") and Resistance ("Ceiling") levels.

    A valid level must be touched at least `min_touches` times (default: 2)
    within `zone_tolerance_pips`.
    """

    def __init__(
        self,
        min_touches: int = 2,
        zone_tolerance_pips: float = 10.0,
        swing_window: int = 2,
    ) -> None:
        self.min_touches = min_touches
        self.zone_tolerance_pips = zone_tolerance_pips
        self.swing_window = swing_window

    def _cluster_levels(self, points: list[float], tolerance: float, kind: str) -> list[LevelZone]:
        clusters: list[list[float]] = []
        for p in sorted(points):
            placed = False
            for cluster in clusters:
                mean = sum(cluster) / len(cluster)
                if abs(p - mean) <= tolerance:
                    cluster.append(p)
                    placed = True
                    break
            if not placed:
                clusters.append([p])

        zones = [
            LevelZone(price=round(sum(c) / len(c), 6), touches=len(c), kind=kind)
            for c in clusters
            if len(c) >= self.min_touches
        ]
        return zones

    def detect(self, candles: list[Candle]) -> tuple[list[LevelZone], list[LevelZone]]:
        if len(candles) < (self.swing_window * 2 + 1):
            return [], []

        symbol = candles[0].symbol
        tolerance = self.zone_tolerance_pips * pip_size(symbol)
        swing_lows: list[float] = []
        swing_highs: list[float] = []

        w = self.swing_window
        for i in range(w, len(candles) - w):
            window = candles[i - w : i + w + 1]
            cur = candles[i]
            if cur.low == min(c.low for c in window):
                swing_lows.append(cur.low)
            if cur.high == max(c.high for c in window):
                swing_highs.append(cur.high)

        supports = self._cluster_levels(swing_lows, tolerance, "SUPPORT")
        resistances = self._cluster_levels(swing_highs, tolerance, "RESISTANCE")
        return supports, resistances

    def nearest_support(self, price: float, supports: list[LevelZone]) -> LevelZone | None:
        below = [s for s in supports if s.price <= price]
        if not below:
            return None
        return max(below, key=lambda s: s.price)

    def nearest_resistance(self, price: float, resistances: list[LevelZone]) -> LevelZone | None:
        above = [r for r in resistances if r.price >= price]
        if not above:
            return None
        return min(above, key=lambda r: r.price)
