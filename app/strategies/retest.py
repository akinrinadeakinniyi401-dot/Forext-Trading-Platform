"""Strategy D: Retest Trading (breakout of a key level, pullback to the level, rejection/continuation)."""
from __future__ import annotations

from typing import Any

from app.analysis import indicators as ind
from app.strategies.base import Decision, EntryIntent, ManageAction, MarketContext, Strategy


class RetestTrading(Strategy):
    id = "retest_trading"
    name = "Retest Trading"
    version = "1.0.0"
    status = "TESTING"
    description = "Waits for a breakout of a key level, then trades the first confirmed retest that holds the level."
    default_params: dict[str, Any] = {
        "level_bars": 30, "atr_period": 14, "break_buffer_atr": 0.15, "min_bars_after_break": 2,
        "max_bars_after_break": 30, "retest_tolerance_atr": 0.3, "min_wick_ratio": 0.3,
        "sl_atr": 1.0, "rr": 2.0, "breakeven_r": 1.0, "max_spread_atr_frac": 0.2,
    }
    spec = {
        "supported_instruments": "Any instrument",
        "entry_conditions": "Level = extreme of prior level_bars. Break: close beyond level+buffer. Retest within "
                            "[min,max] bars: price returns within tolerance of the level, never closes back through "
                            "it, and the latest closed candle rejects (wick ratio) and closes in trade direction.",
        "exit_conditions": "SL/TP; SL to break-even at breakeven_r. Level failure invalidates the setup.",
        "stop_loss": "Beyond the level by sl_atr * ATR (or retest extreme if further).",
        "take_profit": "rr * risk.", "max_orders": "1 per breakout event.", "owner_spec_items_pending": [],
    }

    @staticmethod
    def find_setup(df, p) -> dict | None:
        """Scan history for the most recent unbroken breakout whose retest is the latest closed bar."""
        n = int(p["level_bars"])
        atr = ind.atr(df, p["atr_period"])
        last = len(df) - 1
        for b in range(last - int(p["min_bars_after_break"]), max(n + p["atr_period"], last - int(p["max_bars_after_break"])) - 1, -1):
            a = float(atr.iloc[b - 1])
            if a != a or a <= 0:
                continue
            level_hi = float(df["high"].iloc[b - n:b].max())
            level_lo = float(df["low"].iloc[b - n:b].min())
            buf = p["break_buffer_atr"] * a
            cb = float(df["close"].iloc[b])
            if cb > level_hi + buf:
                direction, level = "BUY", level_hi
            elif cb < level_lo - buf:
                direction, level = "SELL", level_lo
            else:
                continue
            after = df.iloc[b + 1:]
            if direction == "BUY" and (after["close"] < level).any():
                return None
            if direction == "SELL" and (after["close"] > level).any():
                return None
            return {"direction": direction, "level": level, "break_idx": b, "break_time": int(df["time"].iloc[b]),
                    "atr": float(atr.iloc[last])}
        return None

    def decide(self, ctx: MarketContext, params: dict[str, Any]) -> Decision:
        p = self.merged_params(params)
        d = Decision(strategy_id=self.id)
        df = ind.closed_bars(ctx.candles[ctx.timeframe])
        if len(df) < p["level_bars"] + p["atr_period"] + 5:
            d.reason = "insufficient data"
            return d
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
            d.reason = "managing open retest trade"
            return d
        setup = self.find_setup(df, p)
        if setup is None:
            d.reason = "no valid breakout/retest setup"
            return d
        a, level, direction = setup["atr"], setup["level"], setup["direction"]
        if ctx.spread_points * ctx.spec.point > p["max_spread_atr_frac"] * a:
            d.reason = "spread too wide vs ATR"
            return d
        last = df.iloc[-1]
        cm = ind.candle_metrics(df).iloc[-1]
        rng = float(last["high"] - last["low"]) or 1e-12
        tol = p["retest_tolerance_atr"] * a
        sign = 1 if direction == "BUY" else -1
        if direction == "BUY":
            touched = float(last["low"]) <= level + tol
            rejected = float(cm["lower_wick"]) / rng >= p["min_wick_ratio"] and float(last["close"]) > float(last["open"]) \
                and float(last["close"]) > level
            extreme_sl = float(last["low"]) - 0.1 * a
        else:
            touched = float(last["high"]) >= level - tol
            rejected = float(cm["upper_wick"]) / rng >= p["min_wick_ratio"] and float(last["close"]) < float(last["open"]) \
                and float(last["close"]) < level
            extreme_sl = float(last["high"]) + 0.1 * a
        if not (touched and rejected):
            d.reason = "waiting for retest confirmation"
            return d
        entry = ctx.ask if direction == "BUY" else ctx.bid
        level_sl = level - sign * p["sl_atr"] * a
        sl = min(level_sl, extreme_sl) if direction == "BUY" else max(level_sl, extreme_sl)
        risk = abs(entry - sl)
        if risk <= 0:
            d.reason = "invalid stop distance"
            return d
        d.tag = f"brk{setup['break_time']}"   # one trade per breakout event
        d.entries.append(EntryIntent(direction, sl=sl, tp=entry + sign * p["rr"] * risk, reason=f"{direction} retest"))
        d.reason = f"{direction} retest of {level:.5f}"
        return d
