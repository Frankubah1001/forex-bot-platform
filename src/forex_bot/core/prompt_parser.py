from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import re

from forex_bot.shared.models import (
    ALLOWED_MAJOR_CURRENCIES,
    LotTier,
    SentimentMode,
    validate_currency_pair,
)

DEFAULT_SUPPORTED_PAIRS: tuple[str, ...] = (
    "EUR/USD",
    "GBP/USD",
    "USD/JPY",
    "GBP/JPY",
    "AUD/USD",
    "USD/CHF",
    "USD/CAD",
    "NZD/USD",
)

_PAIR_CANDIDATE_RE = re.compile(r"\b([A-Za-z]{3})[/_\-\s]?([A-Za-z]{3})\b")
_EXPLICIT_SLASH_PAIR_RE = re.compile(r"\b([A-Za-z]{3})[/_]([A-Za-z]{3})\b")

# Known common non-pair 6-letter English words that shouldn't be mistaken for currency pairs
_KNOWN_CCY_CODES = ALLOWED_MAJOR_CURRENCIES | {
    "CNY", "CNH", "TRY", "ZAR", "MXN", "RUB", "INR", "BRL", "SGD", "HKD", "SEK", "NOK", "DKK", "PLN", "NGN", "XAU", "BTC", "ETH"
}


@dataclass(frozen=True)
class ParsedBotPrompt:
    raw_prompt: str
    action: str  # START_TRADING, PAUSE, EMERGENCY_STOP, DEALLOCATE
    allocate_amount: Decimal | None = None
    allocate_pct_of_wallet: float | None = None
    deallocate_amount: Decimal | None = None
    target_pairs: list[str] | None = None
    lot_tier: LotTier | None = None
    risk_per_trade_pct: float | None = None
    max_daily_drawdown_pct: float | None = None
    sl_pips: float | None = None
    tp_pips: float | None = None
    max_spread_pips: float | None = None
    sentiment_mode: SentimentMode | None = None
    profile: str | None = None
    notes: list[str] = field(default_factory=list)


class BotPromptInterpreter:
    """Deterministic parser translating natural-language trading prompts into validated bot actions."""

    def __init__(self, available_pairs: tuple[str, ...] = DEFAULT_SUPPORTED_PAIRS) -> None:
        self.available_pairs = tuple(validate_currency_pair(p) for p in available_pairs)

    def parse(self, prompt_text: str) -> ParsedBotPrompt:
        cleaned = prompt_text.strip()
        if not cleaned:
            raise ValueError("Please enter a trading instruction for the bot.")

        lower = cleaned.lower()
        notes: list[str] = []

        # 1. Detect control action
        if any(kw in lower for kw in ("emergency stop", "panic", "close all", "liquidate", "kill switch")):
            return ParsedBotPrompt(
                raw_prompt=cleaned,
                action="EMERGENCY_STOP",
                notes=["Interpreted emergency stop / close all positions command."],
            )

        if any(kw in lower for kw in ("pause", "stop trading", "halt", "hold off")):
            return ParsedBotPrompt(
                raw_prompt=cleaned,
                action="PAUSE",
                notes=["Interpreted graceful pause command (monitors open trades, halts new entries)."],
            )

        if any(kw in lower for kw in ("deallocate", "release", "unallocate", "return to wallet", "move back to wallet")):
            dealloc_amt = self._extract_money_amount(cleaned)
            return ParsedBotPrompt(
                raw_prompt=cleaned,
                action="DEALLOCATE",
                deallocate_amount=dealloc_amt,
                notes=[
                    f"Interpreted deallocation of ${dealloc_amt} back to withdrawable wallet balance."
                    if dealloc_amt is not None
                    else "Interpreted request to release all free (non-margin) bot capital back to wallet."
                ],
            )

        # 2. Extract risk preset profile first (explicit values below can override it)
        profile: str | None = None
        lot_tier: LotTier | None = None
        risk_pct: float | None = None
        dd_pct: float | None = None
        sl_pips: float | None = None
        tp_pips: float | None = None
        max_spread: float | None = None
        sentiment_mode: SentimentMode | None = None

        if any(kw in lower for kw in ("conservative", "safe", "low risk", "cautious")):
            profile = "conservative"
            lot_tier = LotTier.MICRO
            risk_pct = 0.005
            dd_pct = 0.03
            sl_pips = 20.0
            tp_pips = 40.0
            notes.append("Applied Conservative profile (0.5% risk/trade, 3% daily drawdown cap, MICRO lots).")
        elif any(kw in lower for kw in ("aggressive", "high risk", "bold")):
            profile = "aggressive"
            lot_tier = LotTier.MINI
            risk_pct = 0.03
            dd_pct = 0.10
            sl_pips = 30.0
            tp_pips = 75.0
            notes.append("Applied Aggressive profile (3% risk/trade, 10% daily drawdown cap, MINI lots).")
        elif any(kw in lower for kw in ("balanced", "moderate", "medium risk")):
            profile = "balanced"
            lot_tier = LotTier.MICRO
            risk_pct = 0.015
            dd_pct = 0.05
            sl_pips = 25.0
            tp_pips = 50.0
            notes.append("Applied Balanced profile (1.5% risk/trade, 5% daily drawdown cap, MICRO lots).")

        # 3. Extract explicit capital allocation amount or percentage of wallet
        allocate_amount = self._extract_money_amount(cleaned)
        allocate_pct: float | None = None
        if allocate_amount is None:
            pct_match = re.search(
                r"\b(\d+(?:\.\d+)?)\s*%\s*(?:of\s+)?(?:my\s+)?(?:wallet|balance|funds|available)\b",
                lower,
            )
            if pct_match:
                pct_val = float(pct_match.group(1))
                if not (1.0 <= pct_val <= 100.0):
                    raise ValueError("Wallet allocation percentage must be between 1% and 100%.")
                allocate_pct = pct_val / 100.0
                notes.append(f"Allocating {pct_val:.0f}% of available wallet funds.")
            elif any(
                kw in lower
                for kw in (
                    "all my funds",
                    "all funds",
                    "full wallet",
                    "entire wallet",
                    "entire balance",
                    "all available",
                    "all my balance",
                )
            ):
                allocate_pct = 1.0
                notes.append("Allocating 100% of available wallet funds.")

        # 4. Extract explicit currency pairs (and validate against Big 8 allowlist)
        target_pairs = self._extract_pairs(cleaned, lower)
        if target_pairs:
            notes.append(f"Target pairs set to: {', '.join(target_pairs)}.")

        # 5. Extract explicit lot tier
        if re.search(r"\bstandard\b", lower):
            lot_tier = LotTier.STANDARD
        elif re.search(r"\bmini\b", lower):
            lot_tier = LotTier.MINI
        elif re.search(r"\bmicro\b", lower):
            lot_tier = LotTier.MICRO

        # 6. Extract explicit sentiment mode
        if "contrarian" in lower or "fade retail" in lower or "against majority" in lower:
            sentiment_mode = SentimentMode.CONTRARIAN
        elif "follow majority" in lower or "with majority" in lower or "trend majority" in lower:
            sentiment_mode = SentimentMode.FOLLOW_MAJORITY

        # 7. Extract explicit numeric risk / drawdown / SL / TP / spread
        risk_match = re.search(
            r"(?:risk(?:ing)?(?:\s+per\s+trade)?\s*(?:of|at|=)?\s*(\d+(?:\.\d+)?)\s*%|(\d+(?:\.\d+)?)\s*%\s*risk)",
            lower,
        )
        if risk_match:
            val = float(risk_match.group(1) or risk_match.group(2)) / 100.0
            if not (0.001 <= val <= 0.05):
                raise ValueError("Risk per trade must be between 0.1% and 5%.")
            risk_pct = val

        dd_match = re.search(
            r"(?:(?:max\s+)?(?:daily\s+)?drawdown(?:\s+limit)?\s*(?:of|at|=)?\s*(\d+(?:\.\d+)?)\s*%|(\d+(?:\.\d+)?)\s*%\s*(?:max\s+)?(?:daily\s+)?drawdown)",
            lower,
        )
        if dd_match:
            val = float(dd_match.group(1) or dd_match.group(2)) / 100.0
            if not (0.01 <= val <= 0.25):
                raise ValueError("Max daily drawdown must be between 1% and 25%.")
            dd_pct = val

        sl_match = re.search(
            r"(?:(?:stop[\s-]?loss|sl)\s*(?:of|at|=)?\s*(\d+(?:\.\d+)?)\s*(?:pips?)?|(\d+(?:\.\d+)?)\s*pips?\s*(?:stop[\s-]?loss|sl))",
            lower,
        )
        if sl_match:
            sl_pips = max(5.0, float(sl_match.group(1) or sl_match.group(2)))

        tp_match = re.search(
            r"(?:(?:take[\s-]?profit|tp)\s*(?:of|at|=)?\s*(\d+(?:\.\d+)?)\s*(?:pips?)?|(\d+(?:\.\d+)?)\s*pips?\s*(?:take[\s-]?profit|tp))",
            lower,
        )
        if tp_match:
            tp_pips = max(5.0, float(tp_match.group(1) or tp_match.group(2)))

        spread_match = re.search(
            r"(?:max\s+spread\s*(?:of|at|=)?\s*(\d+(?:\.\d+)?)\s*(?:pips?)?)",
            lower,
        )
        if spread_match:
            max_spread = max(0.5, float(spread_match.group(1)))

        return ParsedBotPrompt(
            raw_prompt=cleaned,
            action="START_TRADING",
            allocate_amount=allocate_amount,
            allocate_pct_of_wallet=allocate_pct,
            target_pairs=target_pairs,
            lot_tier=lot_tier,
            risk_per_trade_pct=risk_pct,
            max_daily_drawdown_pct=dd_pct,
            sl_pips=sl_pips,
            tp_pips=tp_pips,
            max_spread_pips=max_spread,
            sentiment_mode=sentiment_mode,
            profile=profile,
            notes=notes,
        )

    def _extract_money_amount(self, text: str) -> Decimal | None:
        patterns = [
            r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)",
            r"\b(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?:usd|dollars?)\b",
            r"\b(?:allocate|fund|invest|use|trade\s+with|deploy|release|deallocate)\s+\$?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?!\s*%|\s*pips?)\b",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                raw = m.group(1).replace(",", "")
                try:
                    val = Decimal(raw)
                except InvalidOperation:
                    continue
                if val > 0:
                    return val
        return None

    def _extract_pairs(self, text: str, lower: str) -> list[str] | None:
        if any(kw in lower for kw in ("all pairs", "all majors", "all supported")):
            return list(self.available_pairs)

        found: list[str] = []

        # First check explicit BASE/QUOTE or BASE_QUOTE notation (strictly validates restricted pairs!)
        for base, quote in _EXPLICIT_SLASH_PAIR_RE.findall(text):
            b, q = base.upper(), quote.upper()
            if b in _KNOWN_CCY_CODES or q in _KNOWN_CCY_CODES:
                pair = validate_currency_pair(f"{b}/{q}")  # raises ValueError on e.g. USD/CNY
                if pair not in self.available_pairs:
                    raise ValueError(
                        f"Pair '{pair}' is not active in the current market feed. Available pairs: {', '.join(self.available_pairs)}"
                    )
                if pair not in found:
                    found.append(pair)

        # Also catch compact pairs like EURUSD, GBPJPY
        for base, quote in _PAIR_CANDIDATE_RE.findall(text):
            b, q = base.upper(), quote.upper()
            if b in _KNOWN_CCY_CODES and q in _KNOWN_CCY_CODES and b != q:
                pair = validate_currency_pair(f"{b}/{q}")
                if pair in self.available_pairs and pair not in found:
                    found.append(pair)

        return found or None
