"""Common strategy interface and shared data types."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd


@dataclass
class SymbolSpec:
    symbol: str
    digits: int = 5
    point: float = 0.00001
    tick_size: float = 0.00001
    tick_value: float = 1.0            # account-currency value of one tick for 1 lot (loss side)
    contract_size: float = 100000.0
    min_lot: float = 0.01
    max_lot: float = 100.0
    lot_step: float = 0.01
    stops_level_points: float = 0.0
    margin_per_lot: float = 0.0        # margin (account currency) required for 1 lot
    trade_allowed: bool = True

    @classmethod
    def from_dict(cls, symbol: str, d: dict[str, Any]) -> "SymbolSpec":
        keys = cls.__dataclass_fields__.keys()
        clean = {k: v for k, v in d.items() if k in keys and k != "symbol" and v is not None}
        return cls(symbol=symbol, **clean)


@dataclass
class PositionView:
    ticket: str
    direction: str       # BUY | SELL
    volume: float
    open_price: float
    sl: float
    tp: float
    profit: float = 0.0
    strategy_id: Optional[str] = None
    open_time: int = 0


@dataclass
class MarketContext:
    symbol: str
    spec: SymbolSpec
    candles: dict[str, pd.DataFrame]      # timeframe -> OHLCV incl. forming last bar
    bid: float
    ask: float
    equity: float = 0.0
    positions: list[PositionView] = field(default_factory=list)   # all positions on this symbol
    margin_mode: str = "HEDGING"
    timeframe: str = "M5"

    @property
    def spread_points(self) -> float:
        return (self.ask - self.bid) / self.spec.point if self.spec.point else 0.0


@dataclass
class EntryIntent:
    direction: str            # BUY | SELL
    sl: float
    tp: float = 0.0
    entry_index: int = 0
    reason: str = ""


@dataclass
class ManageAction:
    kind: str                 # CLOSE | MODIFY | PARTIAL_CLOSE
    ticket: str
    new_sl: Optional[float] = None
    new_tp: Optional[float] = None
    fraction: float = 0.0
    reason: str = ""


@dataclass
class Decision:
    strategy_id: str
    entries: list[EntryIntent] = field(default_factory=list)
    actions: list[ManageAction] = field(default_factory=list)
    reason: str = "no signal"
    tag: str = ""             # idempotency tag (bar time or event id)

    @property
    def no_trade(self) -> bool:
        return not self.entries and not self.actions


class Strategy(ABC):
    id: str = ""
    name: str = ""
    version: str = "1.0.0"
    description: str = ""
    supported_platforms = ("MT4", "MT5")
    supported_timeframes = ("M1", "M5", "M15", "M30", "H1", "H4")
    status: str = "DRAFT"                 # DRAFT | TESTING | ACTIVE | DISABLED (initial value; admin can change)
    requires_hedging: bool = False
    default_params: dict[str, Any] = {}
    higher_timeframe_key: Optional[str] = None  # param name holding the higher timeframe
    spec: dict[str, Any] = {}             # human-readable specification (entry/exit/SL/TP/sizing/limits)

    def merged_params(self, overrides: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        p = dict(self.default_params)
        for k, v in (overrides or {}).items():
            if k in p and v is not None:
                p[k] = type(p[k])(v) if p[k] is not None and not isinstance(p[k], (list, dict)) else v
        return p

    def required_timeframes(self, tf: str, params: dict[str, Any]) -> list[str]:
        out = [tf]
        if self.higher_timeframe_key and params.get(self.higher_timeframe_key):
            out.append(params[self.higher_timeframe_key])
        return out

    @abstractmethod
    def decide(self, ctx: MarketContext, params: dict[str, Any]) -> Decision:
        """Return entries to open and management actions for existing positions of this strategy."""

    def own_positions(self, ctx: MarketContext) -> list[PositionView]:
        return [p for p in ctx.positions if p.strategy_id == self.id]


def position_risk_money(pos: PositionView, spec: SymbolSpec) -> float:
    """Money at risk if the position's SL is hit (0 if no SL)."""
    if not pos.sl or spec.tick_size <= 0:
        return 0.0
    return round(abs(pos.open_price - pos.sl) / spec.tick_size, 6) * spec.tick_value * pos.volume
