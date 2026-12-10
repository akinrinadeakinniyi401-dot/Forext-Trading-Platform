"""Automatic strategy selection. May return NO TRADE; never changes user risk settings."""
from __future__ import annotations

from typing import Any, Optional

from app.strategies.base import Decision, MarketContext, Strategy

AUTO_ID = "AUTO"
# Most specific / event-driven setups first (breakout->retest beats breakout beats momentum beats trend).
PRIORITY = ["retest_trading", "breakout_trading", "momentum_scalping", "trend_following"]
REGIME = {"retest_trading": "BREAKOUT_RETEST", "breakout_trading": "STRONG_BREAKOUT",
          "momentum_scalping": "STRONG_MOMENTUM", "trend_following": "ESTABLISHED_TREND"}


def select_and_decide(ctx: MarketContext, strategies: dict[str, Strategy], enabled_ids: list[str],
                      params_by_strategy: dict[str, dict[str, Any]]) -> Decision:
    """Evaluate enabled strategies and pick at most one entry signal.

    * Management of existing positions is always delegated to the strategy that opened them.
    * New entries are skipped if ANY position already exists on the symbol from another strategy.
    * Conflicting directions between candidate strategies -> NO TRADE.
    """
    out = Decision(strategy_id=AUTO_ID, reason="AUTO: no tradeable market condition (NO TRADE)")
    candidates: list[tuple[Strategy, Decision]] = []
    for sid in PRIORITY + [s for s in enabled_ids if s not in PRIORITY]:
        strat = strategies.get(sid)
        if strat is None or sid not in enabled_ids:
            continue
        dec = strat.decide(ctx, params_by_strategy.get(sid, {}))
        out.actions.extend(dec.actions)
        if dec.entries:
            candidates.append((strat, dec))
        if dec.tag and not out.tag:
            out.tag = dec.tag
    if not candidates:
        return out
    if ctx.positions:
        out.reason = "AUTO: existing position on symbol, no new entries"
        return out
    directions = {c[1].entries[0].direction for c in candidates}
    if len(directions) > 1:
        out.reason = "AUTO: conflicting strategy signals (NO TRADE)"
        return out
    strat, dec = candidates[0]
    out.entries = dec.entries
    out.tag = dec.tag or out.tag
    out.strategy_id = strat.id
    out.reason = f"AUTO: {REGIME.get(strat.id, strat.id)} -> {strat.name} {dec.entries[0].direction}"
    return out


def selected_strategy_ids(strategies: dict[str, Strategy], requested: Optional[list[str]], allow_draft: bool) -> list[str]:
    ids = requested or list(strategies)
    return [i for i in ids if i in strategies and (allow_draft or strategies[i].status != "DRAFT")]
