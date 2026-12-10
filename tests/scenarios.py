"""Deterministic synthetic market scenarios used by the strategy tests."""
import numpy as np
import pandas as pd

from app.strategies.base import MarketContext, SymbolSpec
from tests.helpers import EURUSD_SPEC

SPEC = SymbolSpec.from_dict("EURUSD", EURUSD_SPEC)


def mk(close, tf=300, t0=1_700_000_000, rng=0.0002, vols=None):
    close = np.array(close, float)
    o = np.concatenate([[close[0]], close[:-1]])
    return pd.DataFrame({"time": t0 + np.arange(len(close)) * tf, "open": o, "high": np.maximum(o, close) + rng / 2,
                         "low": np.minimum(o, close) - rng / 2, "close": close,
                         "volume": np.full(len(close), 100.0) if vols is None else vols, "spread": 8.0})


def rows_to_df(rows, tf=300, t0=1_700_000_000, vols=None):
    a = np.array(rows, float)
    return pd.DataFrame({"time": t0 + np.arange(len(a)) * tf, "open": a[:, 0], "high": a[:, 1], "low": a[:, 2], "close": a[:, 3],
                         "volume": np.full(len(a), 100.0) if vols is None else vols, "spread": 8.0})


def flat(n, level=1.1000, amp=0.0001, seed=5):
    r = np.random.default_rng(seed)
    out = []
    for _ in range(n):
        c, o = level + r.uniform(-amp, amp), level + r.uniform(-amp, amp)
        out.append([o, max(o, c) + 0.00008, min(o, c) - 0.00008, c])
    return out


def ctx(df, extra=None, positions=None, tf="M5", margin_mode="HEDGING", spread_points=8.0):
    c = float(df["close"].iloc[-1])
    half = spread_points * SPEC.point / 2
    candles = {tf: df}
    candles.update(extra or {})
    return MarketContext("EURUSD", SPEC, candles, bid=c - half, ask=c + half, positions=positions or [], timeframe=tf, margin_mode=margin_mode)


def momentum_up(seed=3, impulse=0.0018):
    rng = np.random.default_rng(seed)
    base = 1.10 + np.cumsum(rng.normal(0.00003, 0.0002, 300))
    df = mk(np.concatenate([base, [base[-1] + impulse, base[-1] + impulse]]))
    htf = mk(1.10 + np.cumsum(rng.normal(0.00006, 0.0003, 200)), tf=900)
    return df, htf


def momentum_down(seed=3, impulse=0.0018):
    rng = np.random.default_rng(seed)
    base = 1.10 + np.cumsum(rng.normal(-0.00003, 0.0002, 300))
    df = mk(np.concatenate([base, [base[-1] - impulse, base[-1] - impulse]]))
    htf = mk(1.10 + np.cumsum(rng.normal(-0.00006, 0.0003, 200)), tf=900)
    return df, htf


def breakout_up():
    rows = flat(60)
    hi = max(r[1] for r in rows[-20:])
    rows2 = rows + [[hi, hi + 0.0012, hi - 0.00005, hi + 0.0011], [hi + 0.0011, hi + 0.0013, hi + 0.0009, hi + 0.0012]]
    vols = np.full(len(rows2), 100.0)
    vols[-2] = 300
    return rows_to_df(rows2, vols=vols), hi


def retest_up():
    rows = flat(70)
    hi = max(r[1] for r in rows[-30:])
    seq = rows + [[hi, hi + 0.0012, hi - 0.0001, hi + 0.0010]]
    for _ in range(4):
        seq.append([hi + 0.0010, hi + 0.0013, hi + 0.0008, hi + 0.0011])
    seq.append([hi + 0.0004, hi + 0.0008, hi - 0.00005, hi + 0.0007])   # retest bar: dips to the level, rejects
    seq.append([hi + 0.0007, hi + 0.0008, hi + 0.0006, hi + 0.0007])    # forming bar
    return rows_to_df(seq), hi


def trend_data(seed=7, n=700):
    rng = np.random.default_rng(seed)
    c = 1.10 + np.cumsum(rng.normal(0.00006, 0.0004, n))
    return mk(c, tf=900, rng=0.0005), mk(c[::4][:175], tf=3600, rng=0.0010)
