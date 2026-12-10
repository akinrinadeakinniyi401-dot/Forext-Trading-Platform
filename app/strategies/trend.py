"""Strategy B: Trend Following (pullback entries in the direction of the higher-timeframe trend)."""
from __future__ import annotations

from typing import Any

from app.analysis import indicators as ind
from app.strategies.base import Decision, EntryIntent, ManageAction, MarketContext, Strategy


class TrendFollowing(Strategy):
    id = "trend_following"
    name = "Trend Following"
    version = "1.0.0"
    status = "TESTING"
    description = "Trades pullbacks to the fast EMA in the direction of the higher-timeframe trend and market structure."
    higher_timeframe_key = "htf"
    default_params: dict[str, Any] = {
        "htf": "H1", "htf_ema": 100, "ema_fast": 20, "ema_slow": 50, "atr_period": 14, "adx_period": 14,
        "adx_min": 20.0, "rsi_period": 14, "rsi_low": 42.0, "rsi_high": 72.0, "struct_left": 3, "struct_right": 3,
        "sl_atr_mult": 1.5, "rr": 2.0, "breakeven_r": 1.0, "max_spread_atr_frac": 0.2,
        "exit_on_slow_ema_break": True,
    }
    spec = {
        "supported_instruments": "Any instrument",
        "entry_conditions": "HTF close above/below HTF EMA; market structure BULL/BEAR on HTF; ADX >= adx_min; "
                            "EMA fast > slow (sell: reverse); pullback (prior close beyond fast EMA) then close back "
                            "in trend direction; RSI within [rsi_low, rsi_high] (mirrored for sells); MACD hist rising.",
        "exit_conditions": "Close beyond slow EMA against the trade; SL/TP.",
        "stop_loss": "Beyond the pullback swing (min sl_atr_mult*ATR from entry).",
        "take_profit": "rr * risk.",
        "profit_protection": "Move SL to break-even at breakeven_r.",
        "max_orders": "1 per symbol.", "owner_spec_items_pending": [],
    }

    def decide(self, ctx: MarketContext, params: dict[str, Any]) -> Decision:
        p = self.merged_params(params)
        d = Decision(strategy_id=self.id)
        df = ind.closed_bars(ctx.candles[ctx.timeframe])
        htf = ind.closed_bars(ctx.candles[p["htf"]]) if p["htf"] in ctx.candles else None
        if len(df) < max(p["ema_slow"], 40) + 5 or htf is None or len(htf) < p["htf_ema"] + 10:
            d.reason = "insufficient data"
            return d
        atr = ind.atr(df, p["atr_period"])
        a = float(atr.iloc[-1])
        ema_f, ema_s = ind.ema(df["close"], p["ema_fast"]), ind.ema(df["close"], p["ema_slow"])
        d.tag = str(int(df["time"].iloc[-1]))
        own = self.own_positions(ctx)
        # --- management
        for pos in own:
            sign = 1 if pos.direction == "BUY" else -1
            c = float(df["close"].iloc[-1])
            if p["exit_on_slow_ema_break"] and sign * (c - float(ema_s.iloc[-1])) < 0:
                d.actions.append(ManageAction("CLOSE", pos.ticket, reason="closed beyond slow EMA"))
                continue
            if pos.sl:
                risk = abs(pos.open_price - pos.sl)
                moved = sign * (c - pos.open_price)
                be = pos.open_price
                if risk > 0 and moved >= p["breakeven_r"] * risk and sign * (be - pos.sl) > 0:
                    d.actions.append(ManageAction("MODIFY", pos.ticket, new_sl=round(be, ctx.spec.digits),
                                                  reason="break-even"))
        if own:
            d.reason = "managing open position"
            return d
        # --- entries
        htf_ema = ind.ema(htf["close"], p["htf_ema"])
        bias = "BULL" if htf["close"].iloc[-1] > htf_ema.iloc[-1] else "BEAR"
        if ind.structure_bias(htf, p["struct_left"], p["struct_right"]) != bias:
            d.reason = "HTF structure does not confirm trend"
            return d
        if float(ind.adx(df, p["adx_period"]).iloc[-1]) < p["adx_min"]:
            d.reason = "ADX below minimum (no trend)"
            return d
        if ctx.spread_points * ctx.spec.point > p["max_spread_atr_frac"] * a:
            d.reason = "spread too wide vs ATR"
            return d
        rsi = float(ind.rsi(df["close"], p["rsi_period"]).iloc[-1])
        _, _, hist = ind.macd(df["close"])
        c, prev_c = float(df["close"].iloc[-1]), float(df["close"].iloc[-2])
        if bias == "BULL" and ema_f.iloc[-1] > ema_s.iloc[-1] and prev_c < ema_f.iloc[-2] \
                and c > ema_f.iloc[-1] and p["rsi_low"] <= rsi <= p["rsi_high"] and hist.iloc[-1] > hist.iloc[-2]:
            swing = float(df["low"].iloc[-6:].min())
            entry = ctx.ask
            sl = min(swing - 0.1 * a, entry - p["sl_atr_mult"] * a)
            d.entries.append(EntryIntent("BUY", sl=sl, tp=entry + p["rr"] * (entry - sl), reason="bull pullback"))
        elif bias == "BEAR" and ema_f.iloc[-1] < ema_s.iloc[-1] and prev_c > ema_f.iloc[-2] \
                and c < ema_f.iloc[-1] and (100 - p["rsi_high"]) <= rsi <= (100 - p["rsi_low"]) \
                and hist.iloc[-1] < hist.iloc[-2]:
            swing = float(df["high"].iloc[-6:].max())
            entry = ctx.bid
            sl = max(swing + 0.1 * a, entry + p["sl_atr_mult"] * a)
            d.entries.append(EntryIntent("SELL", sl=sl, tp=entry - p["rr"] * (sl - entry), reason="bear pullback"))
        d.reason = d.entries[0].reason if d.entries else "no pullback entry"
        return d
