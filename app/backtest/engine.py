"""Simple historical backtester for the strategy modules (bar-by-bar, conservative fills).

It is a *research aid*, not a promise of live results. Assumptions are explicit: entries fill at the next bar's open
plus half the spread, SL is assumed hit before TP when both lie inside one bar, commission and slippage are inputs.
Historical data should be exported from the broker's own terminal (spread column included).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

from app.analysis.indicators import atr
from app.risk.sizing import RiskParams, position_size
from app.strategies.base import MarketContext, PositionView, Strategy, SymbolSpec


@dataclass
class BtTrade:
    direction: str
    entry: float
    sl: float
    tp: float
    volume: float
    open_i: int
    close_i: int = -1
    close_price: float = 0.0
    pnl: float = 0.0
    reason: str = ""


@dataclass
class BtResult:
    trades: list[BtTrade] = field(default_factory=list)
    final_equity: float = 0.0
    max_drawdown_pct: float = 0.0
    equity_curve: list[float] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        pl = [t.pnl for t in self.trades]
        wins, losses = [p for p in pl if p > 0], [p for p in pl if p < 0]
        return {"trades": len(pl), "win_rate_pct": round(len(wins) / len(pl) * 100, 1) if pl else 0.0,
                "net_profit": round(sum(pl), 2), "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses else None,
                "max_drawdown_pct": round(self.max_drawdown_pct, 2), "final_equity": round(self.final_equity, 2)}


def run_backtest(strategy: Strategy, df: pd.DataFrame, spec: SymbolSpec, timeframe: str = "M5", params: Optional[dict] = None,
                 htf_df: Optional[pd.DataFrame] = None, htf_name: Optional[str] = None, start_equity: float = 10_000.0,
                 risk: Optional[RiskParams] = None, commission_per_lot: float = 7.0, warmup: int = 250) -> BtResult:
    """df columns: time, open, high, low, close, volume, spread(points). htf_df is aligned by time (closed bars only)."""
    risk = risk or RiskParams(size_mode="PERCENT", risk_percent=0.5, max_risk_per_trade_pct=1.0)
    res = BtResult(final_equity=start_equity)
    equity, peak = start_equity, start_equity
    open_pos: list[BtTrade] = []
    queue: list[tuple[Any, ...]] = []
    for i in range(warmup, len(df) - 1):
        bar = df.iloc[i]
        # 1. manage fills on the current bar for open positions (SL first: conservative)
        for t in list(open_pos):
            sign = 1 if t.direction == "BUY" else -1
            hit_sl = (bar["low"] <= t.sl) if sign == 1 else (bar["high"] >= t.sl)
            hit_tp = t.tp and ((bar["high"] >= t.tp) if sign == 1 else (bar["low"] <= t.tp))
            px = None
            if hit_sl:
                px, why = t.sl, "SL"
            elif hit_tp:
                px, why = t.tp, "TP"
            if px is not None:
                _close(t, px, i, why, spec, commission_per_lot)
                equity += t.pnl
                open_pos.remove(t)
                res.trades.append(t)
        # 2. execute entries queued from the previous bar at this bar's open
        for dirn, sl, tp, vol, reason in queue:
            half = df["spread"].iloc[i] * spec.point / 2
            entry = bar["open"] + (half if dirn == "BUY" else -half)
            open_pos.append(BtTrade(dirn, entry, sl, tp, vol, i, reason=reason))
        queue = []
        # 3. decide on the closed bar i (bar i+1 is "forming" from the strategy's point of view)
        window = df.iloc[max(0, i - 400): i + 2].reset_index(drop=True)   # includes one extra forming row
        candles = {timeframe: window}
        if htf_df is not None and htf_name:
            h = htf_df[htf_df["time"] <= bar["time"]].tail(400)
            candles[htf_name] = pd.concat([h, h.tail(1)]).reset_index(drop=True)   # duplicate last row stands in for forming bar
        mid = float(df["close"].iloc[i])
        half = float(df["spread"].iloc[i]) * spec.point / 2
        positions = [PositionView(str(id(t)), t.direction, t.volume, t.entry, t.sl, t.tp,
                                  (bar["close"] - t.entry) * (1 if t.direction == "BUY" else -1) / spec.tick_size * spec.tick_value * t.volume,
                                  strategy.id, int(df["time"].iloc[t.open_i])) for t in open_pos]
        ctx = MarketContext(spec.symbol, spec, candles, bid=mid - half, ask=mid + half, equity=equity, positions=positions, timeframe=timeframe)
        dec = strategy.decide(ctx, params or {})
        by_id = {str(id(t)): t for t in open_pos}
        for a in dec.actions:
            t = by_id.get(a.ticket)
            if t is None:
                continue
            if a.kind == "CLOSE":
                _close(t, mid, i, a.reason or "exit", spec, commission_per_lot)
                equity += t.pnl
                open_pos.remove(t)
                res.trades.append(t)
            elif a.kind == "MODIFY" and a.new_sl:
                t.sl = a.new_sl
        for e in dec.entries:
            entry_ref = ctx.ask if e.direction == "BUY" else ctx.bid
            size = position_size(risk, equity, entry_ref, e.sl, spec)
            if size.ok:
                queue.append((e.direction, e.sl, e.tp, size.volume, e.reason))
        floating = sum(_pnl(t, mid, spec, 0) for t in open_pos)
        eq = equity + floating
        peak = max(peak, eq)
        res.max_drawdown_pct = max(res.max_drawdown_pct, (peak - eq) / peak * 100)
        res.equity_curve.append(eq)
    for t in list(open_pos):
        _close(t, float(df["close"].iloc[-1]), len(df) - 1, "end of data", spec, commission_per_lot)
        equity += t.pnl
        res.trades.append(t)
    res.final_equity = equity
    return res


def _pnl(t: BtTrade, price: float, spec: SymbolSpec, commission_per_lot: float) -> float:
    sign = 1 if t.direction == "BUY" else -1
    return sign * (price - t.entry) / spec.tick_size * spec.tick_value * t.volume - commission_per_lot * t.volume


def _close(t: BtTrade, price: float, i: int, reason: str, spec: SymbolSpec, commission_per_lot: float) -> None:
    t.close_i, t.close_price, t.reason = i, price, reason
    t.pnl = _pnl(t, price, spec, commission_per_lot)
