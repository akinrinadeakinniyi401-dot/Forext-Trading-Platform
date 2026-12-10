"""Position sizing. Always based on equity (never balance) and the broker's symbol specification."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Optional

from app.strategies.base import SymbolSpec


@dataclass
class RiskParams:
    size_mode: str = "FIXED"             # FIXED | PERCENT | AUTO
    fixed_lot: float = 0.01
    risk_percent: float = 0.5
    auto_risk_percent: float = 0.5
    max_risk_per_trade_pct: float = 1.0
    max_total_open_risk_pct: float = 3.0
    max_positions: int = 5
    max_orders_per_symbol: int = 3
    max_daily_loss_pct: float = 3.0
    max_drawdown_pct: float = 10.0
    max_spread_points: float = 40.0
    max_slippage_points: int = 10
    min_free_margin_pct: float = 50.0
    max_total_lots: float = 1.0

    @classmethod
    def from_row(cls, row) -> "RiskParams":
        return cls(**{k: getattr(row, k) for k in cls.__dataclass_fields__})


@dataclass
class SizeResult:
    volume: float
    ok: bool
    reason: str = ""
    risk_money: float = 0.0


def round_down_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    d_step = Decimal(str(step))
    q = (Decimal(str(value)) / d_step).to_integral_value(rounding=ROUND_DOWN) * d_step
    return float(q)


def loss_per_lot(entry: float, sl: float, spec: SymbolSpec) -> float:
    """Account-currency loss for 1 lot if SL is hit (tick value already in account currency)."""
    if spec.tick_size <= 0 or spec.tick_value <= 0:
        return 0.0
    return round(abs(entry - sl) / spec.tick_size, 6) * spec.tick_value


def normalise_volume(vol: float, spec: SymbolSpec) -> SizeResult:
    v = round_down_to_step(vol, spec.lot_step)
    if v < spec.min_lot - 1e-12:
        return SizeResult(0.0, False, f"volume below broker minimum lot {spec.min_lot}")
    if v > spec.max_lot:
        v = round_down_to_step(spec.max_lot, spec.lot_step)
    return SizeResult(round(v, 8), True)


def lots_for_risk(risk_money: float, entry: float, sl: float, spec: SymbolSpec) -> SizeResult:
    lpl = loss_per_lot(entry, sl, spec)
    if lpl <= 0:
        return SizeResult(0.0, False, "cannot compute loss per lot (missing symbol tick data or zero SL distance)")
    res = normalise_volume(risk_money / lpl, spec)
    if not res.ok:
        return SizeResult(0.0, False, "risk budget too small for broker minimum lot")
    res.risk_money = res.volume * lpl
    return res


def position_size(cfg: RiskParams, equity: float, entry: float, sl: float, spec: SymbolSpec,
                  free_margin: Optional[float] = None, open_lots: float = 0.0) -> SizeResult:
    if equity <= 0:
        return SizeResult(0.0, False, "no equity information")
    mode = cfg.size_mode.upper()
    if mode == "FIXED":
        res = normalise_volume(cfg.fixed_lot, spec)
        if res.ok:
            res.risk_money = res.volume * loss_per_lot(entry, sl, spec)
        return res
    if mode == "PERCENT":
        return lots_for_risk(equity * cfg.risk_percent / 100.0, entry, sl, spec)
    if mode == "AUTO":
        pct = min(cfg.auto_risk_percent, cfg.max_risk_per_trade_pct)
        res = lots_for_risk(equity * pct / 100.0, entry, sl, spec)
        if not res.ok:
            return res
        caps = [res.volume, round(max(0.0, cfg.max_total_lots - open_lots), 8)]
        if free_margin is not None and spec.margin_per_lot > 0:
            caps.append(0.3 * free_margin / spec.margin_per_lot)   # use at most 30% of free margin per trade
        out = normalise_volume(min(caps), spec)
        if out.ok:
            out.risk_money = out.volume * loss_per_lot(entry, sl, spec)
        return out
    return SizeResult(0.0, False, f"unknown size mode {cfg.size_mode}")
