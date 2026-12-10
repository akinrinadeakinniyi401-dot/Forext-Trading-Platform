"""Strategy A: Momentum Scalping.

The owner's rules are only partly specified, so this module is an explicit, configurable implementation
using documented defaults. It stays DRAFT (demo only) until the owner completes ``OWNER_SPEC`` below and an
administrator promotes it. Nothing here claims profitability.
"""
from __future__ import annotations

from typing import Any

from app.analysis import indicators as ind
from app.strategies.base import (Decision, EntryIntent, ManageAction, MarketContext, Strategy, position_risk_money)

# Items the owner must define before live deployment (None = undefined). See docs/STRATEGY_CONFIGURATION.md.
OWNER_SPEC: dict[str, Any] = {
    "1_indicators_and_settings": None,
    "2_higher_timeframe_bias": None,
    "3_impulse_detection_formula": None,
    "4_first_entry_conditions": None,
    "5_additional_entry_conditions": None,
    "6_max_entries": None,
    "7_min_distance_between_entries": None,
    "8_fixed_stop_loss_calculation": None,
    "9_meaning_of_50pct_profit_target": None,
    "10_retest_conditions": None,
    "11_basket_profit_calculation": None,
    "12_emergency_exit_conditions": None,
}


class MomentumScalping(Strategy):
    id = "momentum_scalping"
    name = "Momentum Scalping"
    version = "0.1.0"
    status = "DRAFT"
    requires_hedging = True
    description = ("Detects impulsive directional candles confirmed by a higher-timeframe bias, EMA alignment, RSI "
                   "and MACD, then opens a basket according to the configured entry mode.")
    higher_timeframe_key = "htf"
    default_params: dict[str, Any] = {
        "htf": "M15", "htf_ema": 50,
        "ema_fast": 9, "ema_slow": 21,
        "atr_period": 14, "impulse_body_atr": 0.9, "impulse_body_ratio": 0.6,
        "rsi_period": 14, "rsi_buy_min": 55.0, "rsi_sell_max": 45.0, "rsi_extreme": 85.0,
        "max_spread_atr_frac": 0.25,
        "entry_mode": "SIMULTANEOUS",      # SIMULTANEOUS | SEQUENTIAL | PYRAMID
        "simultaneous_count": 3, "max_entries": 3,
        "min_entry_distance_atr": 0.5,     # sequential: distance from last entry in either direction is not required;
        "pyramid_step_atr": 0.75,          # pyramid: favourable move from the last entry required to add
        "sl_atr_mult": 1.5, "tp_atr_mult": 0.0,   # 0 = no fixed TP (basket is managed)
        "basket_trigger_r": 1.0,           # when basket profit >= this many R: protect profits
        "basket_lock_r": 0.3,              # ...by moving every SL to lock this fraction of R (break-even + lock)
        "basket_target_r": 2.5,            # close the basket at this combined profit (in R of total risk)
        "exit_on_ema_cross": True, "exit_on_opposite_impulse": True,
    }
    spec = {
        "supported_instruments": "Any instrument with valid broker specification",
        "entry_conditions": "HTF close vs HTF EMA bias; impulse candle (body >= k*ATR, body ratio >= r) in bias "
                            "direction; EMA fast/slow alignment; RSI > buy_min (sell: < sell_max, not extreme); "
                            "MACD histogram sign; spread <= fraction of ATR.",
        "entry_modes": "SIMULTANEOUS (n orders at once), SEQUENTIAL (one per new impulse bar), PYRAMID (add after "
                       "favourable move of pyramid_step_atr*ATR).",
        "exit_conditions": "Basket profit >= basket_target_r; opposite impulse; EMA cross against the basket.",
        "stop_loss": "Fixed at first entry: entry -/+ sl_atr_mult * ATR; shared by the basket.",
        "take_profit": "Optional tp_atr_mult * ATR; otherwise basket-managed.",
        "profit_protection": "At basket_trigger_r, SL moved to lock basket_lock_r of risk. Never loosened.",
        "max_orders": "max_entries per symbol/direction.",
        "owner_spec_items_pending": [k for k, v in OWNER_SPEC.items() if v is None],
    }

    def _signal(self, ctx: MarketContext, p: dict[str, Any]):
        tf = ctx.timeframe
        df = ind.closed_bars(ctx.candles[tf])
        htf = ind.closed_bars(ctx.candles[p["htf"]]) if p["htf"] in ctx.candles else None
        need = max(p["ema_slow"], p["atr_period"], p["rsi_period"], 35) + 3
        if len(df) < need or htf is None or len(htf) < p["htf_ema"] + 2:
            return None
        atr = ind.atr(df, p["atr_period"])
        ema_f, ema_s = ind.ema(df["close"], p["ema_fast"]), ind.ema(df["close"], p["ema_slow"])
        rsi = ind.rsi(df["close"], p["rsi_period"])
        _, _, hist = ind.macd(df["close"])
        cm = ind.candle_metrics(df)
        htf_ema = ind.ema(htf["close"], p["htf_ema"])
        i = len(df) - 1
        a = float(atr.iloc[i - 1])  # ATR known before the impulse bar
        if not a or a != a:
            return None
        bull_bias = htf["close"].iloc[-1] > htf_ema.iloc[-1]
        bear_bias = htf["close"].iloc[-1] < htf_ema.iloc[-1]
        body, ratio = float(cm["body"].iloc[i]), float(cm["body_ratio"].iloc[i])
        c, o = float(df["close"].iloc[i]), float(df["open"].iloc[i])
        impulse = body >= p["impulse_body_atr"] * a and ratio >= p["impulse_body_ratio"]
        r = float(rsi.iloc[i])
        direction = None
        if impulse and c > o and bull_bias and ema_f.iloc[i] > ema_s.iloc[i] and c > ema_f.iloc[i] \
                and p["rsi_buy_min"] <= r <= p["rsi_extreme"] and hist.iloc[i] > 0:
            direction = "BUY"
        elif impulse and c < o and bear_bias and ema_f.iloc[i] < ema_s.iloc[i] and c < ema_f.iloc[i] \
                and (100 - p["rsi_extreme"]) <= r <= p["rsi_sell_max"] and hist.iloc[i] < 0:
            direction = "SELL"
        return {"df": df, "atr": a, "dir": direction, "impulse": impulse, "bar_time": int(df["time"].iloc[i]),
                "ema_cross_bull": ema_f.iloc[i] > ema_s.iloc[i], "last_close": c,
                "impulse_dir": ("BUY" if c > o else "SELL") if impulse else None}

    def decide(self, ctx: MarketContext, params: dict[str, Any]) -> Decision:
        p = self.merged_params(params)
        sig = self._signal(ctx, p)
        d = Decision(strategy_id=self.id)
        if sig is None:
            d.reason = "insufficient data"
            return d
        d.tag = str(sig["bar_time"])
        own = self.own_positions(ctx)
        a = sig["atr"]
        d.actions += self._manage(ctx, p, sig, own)
        if d.actions and any(x.kind == "CLOSE" for x in d.actions):
            d.reason = "exit conditions met"
            return d
        direction = sig["dir"]
        if direction is None:
            d.reason = "no impulse signal"
            return d
        if ctx.margin_mode == "NETTING":
            d.reason = "netting account: multi-entry strategy disabled"
            return d
        if ctx.spread_points * ctx.spec.point > p["max_spread_atr_frac"] * a:
            d.reason = "spread too wide vs ATR"
            return d
        same = [x for x in own if x.direction == direction]
        opposite = [x for x in own if x.direction != direction]
        if opposite:
            d.reason = "opposite basket open"
            return d
        price = ctx.ask if direction == "BUY" else ctx.bid
        sign = 1 if direction == "BUY" else -1
        if same:
            sl = same[0].sl  # keep the basket's SL (never recomputed/loosened)
        else:
            sl = price - sign * p["sl_atr_mult"] * a
        tp = price + sign * p["tp_atr_mult"] * a if p["tp_atr_mult"] > 0 else 0.0
        n_open, cap = len(same), int(p["max_entries"])
        mode = p["entry_mode"].upper()
        to_open = 0
        if mode == "SIMULTANEOUS":
            to_open = min(int(p["simultaneous_count"]), cap) if n_open == 0 else 0
        elif mode == "SEQUENTIAL":
            to_open = 1 if n_open < cap and not any(x.open_time >= sig["bar_time"] for x in same) else 0
        elif mode == "PYRAMID":
            if n_open == 0:
                to_open = 1
            elif n_open < cap:
                last = max(same, key=lambda x: x.open_time or 0)
                moved = sign * (price - last.open_price)
                to_open = 1 if moved >= p["pyramid_step_atr"] * a else 0
        for k in range(to_open):
            d.entries.append(EntryIntent(direction=direction, sl=sl, tp=tp, entry_index=n_open + k,
                                         reason=f"{mode} impulse {direction}"))
        d.reason = f"{mode} entry x{to_open}" if to_open else "entry conditions met but no additional entry allowed"
        return d

    def _manage(self, ctx: MarketContext, p: dict[str, Any], sig: dict, own: list) -> list[ManageAction]:
        out: list[ManageAction] = []
        if not own:
            return out
        spec = ctx.spec
        total_risk = sum(position_risk_money(x, spec) for x in own)
        profit = sum(x.profit for x in own)
        direction = own[0].direction
        # exits
        reasons = []
        if total_risk > 0 and profit >= p["basket_target_r"] * total_risk:
            reasons.append("basket target reached")
        if p["exit_on_opposite_impulse"] and sig["impulse"] and sig["impulse_dir"] and sig["impulse_dir"] != direction:
            reasons.append("opposite impulse")
        if p["exit_on_ema_cross"] and ((direction == "BUY" and not sig["ema_cross_bull"]) or
                                       (direction == "SELL" and sig["ema_cross_bull"])):
            reasons.append("EMA cross against basket")
        if reasons:
            return [ManageAction("CLOSE", x.ticket, reason="; ".join(reasons)) for x in own]
        # profit protection (monotonic: SL only moves in the favourable direction)
        if total_risk > 0 and profit >= p["basket_trigger_r"] * total_risk:
            sign = 1 if direction == "BUY" else -1
            for x in own:
                lock = x.open_price + sign * p["basket_lock_r"] * abs(x.open_price - x.sl) if x.sl else x.open_price
                better = (x.sl == 0) or (sign * (lock - x.sl) > 0)
                if better:
                    out.append(ManageAction("MODIFY", x.ticket, new_sl=round(lock, ctx.spec.digits),
                                            reason="basket profit protection"))
        return out
