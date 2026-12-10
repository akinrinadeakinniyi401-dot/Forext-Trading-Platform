"""In-memory market data cache fed by the VPS agents (single web instance => process-local is correct)."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import pandas as pd

COLUMNS = ["time", "open", "high", "low", "close", "volume", "spread"]
MAX_BARS = 600


@dataclass
class Tick:
    bid: float
    ask: float
    received: float       # when we received it
    changed: float        # last time bid/ask actually changed


class MarketCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bars: dict[tuple[str, str, str], tuple[pd.DataFrame, float]] = {}
        self._ticks: dict[tuple[str, str], Tick] = {}

    def update_rates(self, account_id: str, symbol: str, tf: str, rows: list[list[float]]) -> None:
        if not rows:
            return
        df = pd.DataFrame(rows, columns=COLUMNS[: len(rows[0])])
        for c in COLUMNS:
            if c not in df:
                df[c] = 0.0
        df = df[COLUMNS].astype({"time": "int64"}).drop_duplicates("time").sort_values("time").tail(MAX_BARS)
        with self._lock:
            self._bars[(account_id, symbol, tf)] = (df.reset_index(drop=True), time.time())

    def update_tick(self, account_id: str, symbol: str, bid: float, ask: float) -> None:
        now = time.time()
        with self._lock:
            old = self._ticks.get((account_id, symbol))
            changed = now if old is None or (old.bid, old.ask) != (bid, ask) else old.changed
            self._ticks[(account_id, symbol)] = Tick(bid, ask, now, changed)

    def get_bars(self, account_id: str, symbol: str, tf: str, max_age: float) -> Optional[pd.DataFrame]:
        with self._lock:
            item = self._bars.get((account_id, symbol, tf))
        if item is None or time.time() - item[1] > max_age:
            return None
        return item[0]

    def get_tick(self, account_id: str, symbol: str, max_age: float) -> Optional[Tick]:
        with self._lock:
            t = self._ticks.get((account_id, symbol))
        if t is None or time.time() - t.received > max_age:
            return None
        return t

    def drop_account(self, account_id: str) -> None:
        with self._lock:
            for k in [k for k in self._bars if k[0] == account_id]:
                del self._bars[k]
            for k in [k for k in self._ticks if k[0] == account_id]:
                del self._ticks[k]


cache = MarketCache()
