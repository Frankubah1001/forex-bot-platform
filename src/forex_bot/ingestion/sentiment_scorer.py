from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Iterable

from forex_bot.shared.models import ALLOWED_MAJOR_CURRENCIES, split_pair


@dataclass(frozen=True)
class NewsHeadline:
    article_id: str
    source_id: str
    source_name: str
    title: str
    summary: str
    url: str
    published_at: datetime
    currencies: tuple[str, ...] = ()
    pairs: tuple[str, ...] = ()
    polarity: float = 0.0  # -1.0 bearish .. +1.0 bullish (overall / base-adjusted)
    pair_polarities: dict[str, float] = field(default_factory=dict)
    provider_type: str = "RSS"  # RSS | ALPHA_VANTAGE | FINNHUB
    attribution: str = ""


# Currency aliases & central bank mappings for the Big 8 major currencies
CURRENCY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "USD": (
        "usd", "us dollar", "u.s. dollar", "greenback", "dxy", "dollar index",
        "federal reserve", "the fed", "fomc", "powell", "non-farm", "nonfarm", "nfp",
        "us cpi", "u.s. cpi", "us pce", "us gdp", "treasury yield",
    ),
    "EUR": (
        "eur", "euro", "eurozone", "euro area", "ecb", "lagarde", "bundesbank",
        "german ifo", "german cpi", "zew",
    ),
    "GBP": (
        "gbp", "pound", "sterling", "cable", "bank of england", "boe", "bailey",
        "uk cpi", "uk gdp", "uk inflation", "british pound",
    ),
    "JPY": (
        "jpy", "yen", "japanese yen", "bank of japan", "boj", "ueda", "tokyo cpi",
        "fx intervention", "japan finance",
    ),
    "CHF": (
        "chf", "swiss franc", "swissie", "snb", "swiss national bank", "switzerland cpi",
    ),
    "AUD": (
        "aud", "aussie", "australian dollar", "rba", "reserve bank of australia",
        "bullock", "australia cpi",
    ),
    "CAD": (
        "cad", "loonie", "canadian dollar", "bank of canada", "boc", "macklem",
        "canada cpi", "canada jobs",
    ),
    "NZD": (
        "nzd", "kiwi", "new zealand dollar", "rbnz", "reserve bank of new zealand",
    ),
}

BULLISH_TERMS: dict[str, float] = {
    "hawkish": 0.45,
    "rate hike": 0.55,
    "hike rates": 0.55,
    "tightening": 0.35,
    "rally": 0.40,
    "rallies": 0.40,
    "surge": 0.50,
    "surges": 0.50,
    "soars": 0.50,
    "jumps": 0.40,
    "climbs": 0.30,
    "gains": 0.30,
    "bullish": 0.45,
    "breakout": 0.35,
    "outperforms": 0.40,
    "stronger": 0.35,
    "strong": 0.25,
    "beats": 0.40,
    "beat estimates": 0.45,
    "upside surprise": 0.50,
    "resilient": 0.30,
    "rebounds": 0.30,
    "recovery": 0.30,
    "higher": 0.20,
    "supportive": 0.25,
    "upgrades": 0.30,
    "accelerates": 0.35,
    "booms": 0.45,
}

BEARISH_TERMS: dict[str, float] = {
    "dovish": -0.45,
    "rate cut": -0.55,
    "cut rates": -0.55,
    "easing": -0.35,
    "plunge": -0.55,
    "plunges": -0.55,
    "slump": -0.45,
    "slumps": -0.45,
    "tumble": -0.50,
    "tumbles": -0.50,
    "drops": -0.35,
    "falls": -0.30,
    "slides": -0.35,
    "sinks": -0.45,
    "bearish": -0.45,
    "breakdown": -0.35,
    "underperforms": -0.40,
    "weaker": -0.35,
    "weak": -0.25,
    "misses": -0.40,
    "miss": -0.30,
    "downside": -0.35,
    "recession": -0.55,
    "crisis": -0.60,
    "crash": -0.65,
    "panic": -0.60,
    "selloff": -0.50,
    "sell-off": -0.50,
    "retreats": -0.30,
    "lower": -0.20,
    "downgrade": -0.40,
    "slowdown": -0.35,
    "contraction": -0.45,
    "stagflation": -0.50,
    "shock": -0.45,
}

_NEGATIONS = ("not", "no", "fails to", "failed to", "unlikely to", "rules out", "without", "fades")
_PAIR_REGEX = re.compile(r"\b([A-Z]{3})[/_\-]?([A-Z]{3})\b")


def extract_pairs_and_currencies(text: str, tracked_pairs: Iterable[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    upper = text.upper()
    lower = text.lower()
    tracked_set = {p.upper() for p in tracked_pairs}

    found_pairs: list[str] = []
    found_ccys: list[str] = []

    for base, quote in _PAIR_REGEX.findall(upper):
        if base in ALLOWED_MAJOR_CURRENCIES and quote in ALLOWED_MAJOR_CURRENCIES and base != quote:
            pair = f"{base}/{quote}"
            if pair not in found_pairs:
                found_pairs.append(pair)
            for c in (base, quote):
                if c not in found_ccys:
                    found_ccys.append(c)

    for ccy, keywords in CURRENCY_KEYWORDS.items():
        if ccy in found_ccys:
            continue
        for kw in keywords:
            if len(kw) <= 3:
                if re.search(rf"\b{re.escape(kw)}\b", lower):
                    found_ccys.append(ccy)
                    break
            elif kw in lower:
                found_ccys.append(ccy)
                break

    # Map detected single currencies onto tracked pairs if no explicit pair was named
    if not found_pairs and found_ccys:
        for pair in tracked_set:
            base, quote = split_pair(pair)
            if base in found_ccys or quote in found_ccys:
                found_pairs.append(pair)

    return tuple(sorted(found_ccys)), tuple(sorted(found_pairs))


def score_headline_polarity(title: str, summary: str = "") -> float:
    """Computes a bounded [-1.0, +1.0] lexicon sentiment polarity score for a Forex headline."""
    # Title carries 2x weight vs summary
    title_l = title.lower()
    summary_l = summary.lower()
    score = 0.0

    def _accumulate(text: str, weight: float) -> float:
        total = 0.0
        for term, val in BULLISH_TERMS.items():
            idx = text.find(term)
            if idx != -1:
                window = text[max(0, idx - 24) : idx]
                sign = -0.7 if any(neg in window for neg in _NEGATIONS) else 1.0
                total += val * weight * sign
        for term, val in BEARISH_TERMS.items():
            idx = text.find(term)
            if idx != -1:
                window = text[max(0, idx - 24) : idx]
                sign = -0.7 if any(neg in window for neg in _NEGATIONS) else 1.0
                total += val * weight * sign
        return total

    score += _accumulate(title_l, 1.0)
    score += _accumulate(summary_l, 0.45)
    return round(max(-1.0, min(1.0, score)), 3)


def compute_pair_polarities(
    title: str,
    summary: str,
    currencies: tuple[str, ...],
    pairs: tuple[str, ...],
    base_polarity: float,
) -> dict[str, float]:
    """Maps headline polarity onto each affected pair (inverting sign when headline is about the quote currency)."""
    if not pairs:
        return {}

    title_upper = title.upper()
    title_lower = title.lower()
    result: dict[str, float] = {}

    for pair in pairs:
        base, quote = split_pair(pair)
        pair_pat = rf"(?:{base}[/_]?{quote})"
        m_pair = re.search(pair_pat, title_upper)
        if m_pair:
            # Check immediate clause around explicit pair mention (before "as"/"after"/"amid"/"on")
            after_clause = title_lower[m_pair.start() :]
            head_clause = re.split(r"\b(?:as|after|amid|while|despite|following)\b", after_clause, maxsplit=1)[0]
            clause_pol = score_headline_polarity(head_clause, "")
            if clause_pol != 0.0:
                result[pair] = clause_pol
                continue
            result[pair] = base_polarity
        elif base_polarity == 0.0:
            result[pair] = 0.0
        elif base in currencies and quote not in currencies:
            result[pair] = base_polarity
        elif quote in currencies and base not in currencies:
            # Bullish quote currency (e.g. Hawkish Fed / strong USD) is bearish for EUR/USD
            result[pair] = round(-base_polarity, 3)
        else:
            result[pair] = round(base_polarity * 0.5, 3)
    return result


def aggregate_pair_news_polarity(
    headlines: Iterable[NewsHeadline],
    symbol: str,
    now_utc: datetime | None = None,
    half_life_hours: float = 4.0,
) -> tuple[float, int]:
    """Time-decayed weighted news polarity for a symbol across recent RSS & API headlines."""
    now = now_utc or datetime.now(timezone.utc)
    weighted_sum = 0.0
    weight_total = 0.0
    count = 0

    for h in headlines:
        pol = h.pair_polarities.get(symbol)
        if pol is None:
            continue
        age_hours = max(0.0, (now - h.published_at).total_seconds() / 3600.0)
        if age_hours > 24.0:
            continue
        decay = 0.5 ** (age_hours / max(half_life_hours, 0.5))
        # Pre-scored institutional/JSON API items get slight weight boost
        provider_w = 1.25 if h.provider_type in {"ALPHA_VANTAGE", "FINNHUB"} else 1.0
        w = decay * provider_w
        weighted_sum += pol * w
        weight_total += w
        count += 1

    if weight_total <= 0.0:
        return 0.0, 0
    return round(max(-1.0, min(1.0, weighted_sum / weight_total)), 3), count
