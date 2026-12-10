"""Symbol normalisation across brokers (suffixes/prefixes, synthetic index names)."""
from __future__ import annotations

import re

_FX_CCY = ["USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD"]
FX_PAIRS = {a + b for a in _FX_CCY for b in _FX_CCY if a != b}
METALS = {"XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD", "XAUEUR", "XAGEUR"}
INDICES = {"US30", "US500", "US100", "NAS100", "USTEC", "DE30", "DE40", "UK100", "JP225", "FR40", "AUS200",
           "HK50", "STOXX50", "SPX500", "DJ30", "GER40", "GER30", "EU50"}
CRYPTO_BASES = ("BTC", "ETH", "LTC", "XRP", "BCH", "ADA", "SOL", "DOGE", "DOT", "BNB", "LNK", "XLM")
ENERGY = {"USOIL", "UKOIL", "XTIUSD", "XBRUSD", "XNGUSD", "BRENT", "WTI"}
SYNTH_WORDS = ("volatility", "boom", "crash", "step", "jump", "range break", "dex", "drift", "bear market", "bull market")


def canonicalize(symbol: str) -> tuple[str, str]:
    """Return (canonical_symbol, category). Unknown symbols keep their own name."""
    raw = symbol.strip()
    low = raw.lower()
    if any(w in low for w in SYNTH_WORDS):
        return raw, "SYNTHETIC"
    cleaned = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    for group, cat in ((FX_PAIRS, "FOREX"), (METALS, "METALS"), (INDICES, "INDICES"), (ENERGY, "ENERGY")):
        # longest base that the cleaned name starts with; remainder must look like a broker suffix
        for base in sorted(group, key=len, reverse=True):
            if cleaned.startswith(base) and len(cleaned) - len(base) <= 3:
                return base, cat
    for c in CRYPTO_BASES:
        if cleaned.startswith(c) and len(cleaned) <= len(c) + 7:
            return cleaned, "CRYPTO"
    return raw, "OTHER"


def find_symbol(candidates: list[str], wanted: str) -> str | None:
    """Find the broker-specific name for a canonical symbol in a symbol list."""
    wanted_c = canonicalize(wanted)[0]
    exact = [c for c in candidates if c == wanted]
    if exact:
        return exact[0]
    matches = [c for c in candidates if canonicalize(c)[0] == wanted_c]
    return sorted(matches, key=len)[0] if matches else None
