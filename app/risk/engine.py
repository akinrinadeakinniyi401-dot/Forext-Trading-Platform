"""Backend risk validation. Every order is checked here regardless of what the Telegram UI allowed."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from app.risk.sizing import RiskParams, loss_per_lot
from app.strategies.base import EntryIntent, PositionView, SymbolSpec


@dataclass
class AccountState:
    equity: float
    balance: float
    free_margin: float
    margin_mode: str = "HEDGING"
    positions: list[tuple[str, PositionView, float]] = field(default_factory=list)  # (symbol, view, risk_money)
    day_start_equity: Optional[float] = None
    peak_equity: Optional[float] = None

    @property
    def total_lots(self) -> float:
        return sum(v.volume for _, v, _ in self.positions)

    @property
    def total_risk(self) -> float:
        return sum(r for _, _, r in self.positions)


@dataclass
class RiskDecision:
    ok: bool
    reasons: list[str] = field(default_factory=list)


def account_breaches(state: AccountState, cfg: RiskParams) -> list[str]:
    out = []
    if state.day_start_equity and state.day_start_equity > 0:
        loss = (state.day_start_equity - state.equity) / state.day_start_equity * 100
        if loss >= cfg.max_daily_loss_pct:
            out.append(f"daily loss limit reached ({loss:.1f}% >= {cfg.max_daily_loss_pct}%)")
    if state.peak_equity and state.peak_equity > 0:
        dd = (state.peak_equity - state.equity) / state.peak_equity * 100
        if dd >= cfg.max_drawdown_pct:
            out.append(f"max drawdown reached ({dd:.1f}% >= {cfg.max_drawdown_pct}%)")
    return out


def check_entry(state: AccountState, cfg: RiskParams, spec: SymbolSpec, symbol: str, intent: EntryIntent,
                entry_price: float, volume: float, spread_points: float) -> RiskDecision:
    r: list[str] = []
    buy = intent.direction == "BUY"
    # protective stop: mandatory, on the correct side, respecting broker stop level
    if not intent.sl or intent.sl <= 0:
        r.append("missing Stop Loss")
    elif (buy and intent.sl >= entry_price) or (not buy and intent.sl <= entry_price):
        r.append("Stop Loss on the wrong side of price")
    elif spec.point and abs(entry_price - intent.sl) / spec.point < spec.stops_level_points:
        r.append("Stop Loss closer than broker stop level")
    if intent.tp and ((buy and intent.tp <= entry_price) or (not buy and intent.tp >= entry_price)):
        r.append("Take Profit on the wrong side of price")
    if not spec.trade_allowed:
        r.append("trading not allowed for this symbol")
    if volume < spec.min_lot - 1e-12 or volume > spec.max_lot + 1e-12:
        r.append("volume outside broker limits")
    elif spec.lot_step > 0 and abs(volume / spec.lot_step - round(volume / spec.lot_step)) > 1e-6:
        r.append("volume not a multiple of broker lot step")
    if spread_points > cfg.max_spread_points:
        r.append(f"spread {spread_points:.0f} > max {cfg.max_spread_points:.0f} points")
    if state.equity <= 0:
        return RiskDecision(False, r + ["no equity information"])
    risk = volume * loss_per_lot(entry_price, intent.sl or entry_price, spec)
    if risk / state.equity * 100 > cfg.max_risk_per_trade_pct + 1e-9:
        r.append(f"risk {risk / state.equity * 100:.2f}% exceeds per-trade max {cfg.max_risk_per_trade_pct}%")
    if (state.total_risk + risk) / state.equity * 100 > cfg.max_total_open_risk_pct + 1e-9:
        r.append("total open risk limit exceeded")
    if len(state.positions) >= cfg.max_positions:
        r.append("maximum simultaneous positions reached")
    if sum(1 for sym, _, _ in state.positions if sym == symbol) >= cfg.max_orders_per_symbol:
        r.append("maximum orders for this instrument reached")
    if state.total_lots + volume > cfg.max_total_lots + 1e-9:
        r.append("maximum total exposure (lots) exceeded")
    if spec.margin_per_lot > 0 and (state.free_margin - spec.margin_per_lot * volume) < state.equity * cfg.min_free_margin_pct / 100:
        r.append("insufficient free margin buffer")
    if state.margin_mode == "NETTING" and any(sym == symbol for sym, _, _ in state.positions):
        r.append("netting account: position already open on this instrument")
    r += account_breaches(state, cfg)
    return RiskDecision(not r, r)
