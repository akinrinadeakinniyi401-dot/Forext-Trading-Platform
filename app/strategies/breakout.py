"""Strategy C: Breakout Trading (consolidation range breakout with false-breakout filters)."""
from __future__ import annotations

from typing import Any

from app.analysis import indicators as ind
from app.strategies.base import Decision, EntryIntent, ManageAction, MarketContext, Strategy


class BreakoutTrading(Strategy):
    id = "breakout_trading"
    name = "Breakout Trading"
    version = "1.0.0"
    status = "TESTING"
    requires_hedging = True  # two staged targets need independent positions
    description = "Trades closes beyond a tight consolidation range with strength and volume confirmation."
    higher_timeframe_key = None
    default_params: dict[str, Any] = {
        "range_bars": 20, "atr_period": 14, "max_range_atr": 4.0, "buffer_atr": 0.1,
        "min_body_atr": 0.6, "min_close_pos": 0.7, "vol_mult": 1.1, "sl_atr_cap": 3.0, "sl_atr_min": 1.0,
        "rr1": 1.5, "rr2": 3.0, "entries": 2, "breakeven_r": 1.0, "max_spread_atr_frac": 0.2,
    }
    spec = {
        "supported_instruments": "Any instrument",
        "entry_conditions": "Prior range_bars form a consolidation (range <= max_range_atr*ATR); close beyond range "
                            "extreme + buffer; body >= min_body_atr*ATR; close in outer part of candle; tick volume "
                            ">= vol_mult * average (false-breakout filters).",
        "exit_conditions": "SL/TP; SL to break-even at breakeven_r.",
        "stop_loss": "Range midpoint clamped between sl_atr_min and sl_atr_cap ATR from entry.",
        "take_profit": "Two staged targets: rr1 and rr2 (entries=2).",
        "max_orders": "entries per breakout.", "owner_spec_items_pending": [],
    }

    def decide(self, ctx: MarketContext, params: dict[str, Any]) -> Decision:
        p = self.merged_params(params)
        d = Decision(strategy_id=self.id)
        df = ind.closed_bars(ctx.candles[ctx.timeframe])
        n = int(p["range_bars"])
        if len(df) < n + p["atr_period"] + 3:
            d.reason = "insufficient data"
            return d
        atr = ind.atr(df, p["atr_period"])
        a = float(atr.iloc[-2])
        d.tag = str(int(df["time"].iloc[-1]))
        own = self.own_positions(ctx)
        c = float(df["close"].iloc[-1])
        for pos in own:
            sign = 1 if pos.direction == "BUY" else -1
            if pos.sl:
                risk = abs(pos.open_price - pos.sl)
                if risk > 0 and sign * (c - pos.open_price) >= p["breakeven_r"] * risk \
                        and sign * (pos.open_price - pos.sl) > 0:
                    d.actions.append(ManageAction("MODIFY", pos.ticket, new_sl=round(pos.open_price, ctx.spec.digits),
                                                  reason="break-even"))
        if own:
            d.reason = "managing open breakout"
            return d
        box = df.iloc[-n - 1:-1]
        hi, lo = float(box["high"].max()), float(box["low"].min())
        if (hi - lo) > p["max_range_atr"] * a:
            d.reason = "no consolidation"
            return d
        if ctx.spread_points * ctx.spec.point > p["max_spread_atr_frac"] * a:
            d.reason = "spread too wide vs ATR"
            return d
        cm = ind.candle_metrics(df).iloc[-1]
        body_ok = float(cm["body"]) >= p["min_body_atr"] * a
        vol_ok = float(df["volume"].iloc[-1]) >= p["vol_mult"] * float(box["volume"].mean()) if "volume" in df else True
        mid = (hi + lo) / 2
        buf = p["buffer_atr"] * a
        direction = None
        if c > hi + buf and cm["close_pos"] >= p["min_close_pos"] and body_ok and vol_ok:
            direction = "BUY"
        elif c < lo - buf and cm["close_pos"] <= 1 - p["min_close_pos"] and body_ok and vol_ok:
            direction = "SELL"
        if direction is None:
            d.reason = "no confirmed breakout"
            return d
        sign = 1 if direction == "BUY" else -1
        entry = ctx.ask if direction == "BUY" else ctx.bid
        dist = min(max(abs(entry - mid), p["sl_atr_min"] * a), p["sl_atr_cap"] * a)
        sl = entry - sign * dist
        targets = [p["rr1"], p["rr2"]][: max(1, int(p["entries"]))]
        if ctx.margin_mode == "NETTING":
            targets = targets[-1:]
        for i, rr in enumerate(targets):
            d.entries.append(EntryIntent(direction, sl=sl, tp=entry + sign * rr * dist, entry_index=i,
                                         reason=f"{direction} breakout"))
        d.reason = f"{direction} breakout of {n}-bar range"
        return d
