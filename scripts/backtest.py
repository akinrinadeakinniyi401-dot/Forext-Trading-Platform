"""Backtest a strategy on a CSV exported from the broker terminal.

CSV columns: time (epoch seconds), open, high, low, close, volume, spread   (spread in points)
Example:
  python scripts/backtest.py --strategy trend_following --csv eurusd_m15.csv --htf-csv eurusd_h1.csv --htf H1 \
      --tf M15 --tick-size 0.00001 --tick-value 1.0 --point 0.00001
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd  # noqa: E402

from app.backtest.engine import run_backtest  # noqa: E402
from app.strategies.base import SymbolSpec  # noqa: E402
from app.strategies.registry import STRATEGIES  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", required=True, choices=list(STRATEGIES))
    ap.add_argument("--csv", required=True)
    ap.add_argument("--htf-csv")
    ap.add_argument("--htf", default=None, help="higher timeframe name, e.g. H1")
    ap.add_argument("--tf", default="M5")
    ap.add_argument("--point", type=float, default=0.00001)
    ap.add_argument("--tick-size", type=float, default=0.00001)
    ap.add_argument("--tick-value", type=float, default=1.0, help="account-currency value of one tick for 1 lot")
    ap.add_argument("--min-lot", type=float, default=0.01)
    ap.add_argument("--lot-step", type=float, default=0.01)
    ap.add_argument("--equity", type=float, default=10000)
    ap.add_argument("--commission", type=float, default=7.0, help="round-turn commission per lot")
    a = ap.parse_args()
    spec = SymbolSpec(symbol="TEST", point=a.point, tick_size=a.tick_size, tick_value=a.tick_value, min_lot=a.min_lot, lot_step=a.lot_step)
    df = pd.read_csv(a.csv)
    htf = pd.read_csv(a.htf_csv) if a.htf_csv else None
    res = run_backtest(STRATEGIES[a.strategy], df, spec, a.tf, htf_df=htf, htf_name=a.htf, start_equity=a.equity, commission_per_lot=a.commission)
    print(json.dumps(res.summary(), indent=2))
    print("\nA backtest is not a prediction. Review drawdown, trade count and data quality before marking a strategy PASSED.")


if __name__ == "__main__":
    main()
