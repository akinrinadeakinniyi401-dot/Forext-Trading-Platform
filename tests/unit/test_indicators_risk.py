import numpy as np
import pandas as pd
import pytest

from app.analysis import indicators as ind
from app.brokers.symbols import canonicalize, find_symbol
from app.risk.engine import AccountState, account_breaches, check_entry
from app.risk.sizing import RiskParams, lots_for_risk, position_size, round_down_to_step
from app.strategies.base import EntryIntent, PositionView, SymbolSpec
from tests.helpers import candles

SPEC = SymbolSpec(symbol="EURUSD", digits=5, point=0.00001, tick_size=0.00001, tick_value=1.0, min_lot=0.01, max_lot=100,
                  lot_step=0.01, stops_level_points=10, margin_per_lot=1000)


def test_ema_rsi_atr_basic():
    s = pd.Series(np.arange(1, 101, dtype=float))
    assert ind.ema(s, 10).iloc[-1] < 100 and ind.ema(s, 10).iloc[-1] > 90
    assert ind.rsi(s, 14).iloc[-1] == 100.0                 # only gains
    assert ind.rsi(s[::-1].reset_index(drop=True), 14).iloc[-1] == pytest.approx(0.0, abs=1e-6)
    df = candles(200)
    a = ind.atr(df, 14)
    assert a.iloc[-1] > 0 and a.isna().sum() == 13


def test_macd_and_adx_shapes():
    df = candles(300, drift=0.0002)
    line, sig, hist = ind.macd(df["close"])
    assert len(line) == len(df) and not np.isnan(hist.iloc[-1])
    assert ind.adx(df, 14).iloc[-1] > 20                    # strong drift -> trending


def test_donchian_excludes_current_bar():
    df = candles(60)
    hi, lo = ind.donchian(df, 20)
    assert hi.iloc[30] == df["high"].iloc[10:30].max()


def _zigzag(direction, n_waves=8, wave=12, step=0.0010, amp=0.0030):
    """Deterministic waves: each peak/trough is higher (or lower) than the previous one."""
    pts, base = [], 1.10
    for w in range(n_waves):
        base += direction * step * wave * 0.5
        for i in range(wave):
            pts.append(base + amp * np.sin(np.pi * i / wave) * (1 if i < wave else 0) + direction * step * i * 0.5 * 0)
        # shift baseline so that swings progress
    closes = np.array(pts) + np.repeat(np.arange(n_waves), wave) * direction * 0.002
    df = pd.DataFrame({"time": np.arange(len(closes)) * 300 + 1_700_000_000, "close": closes})
    df["open"] = df["close"].shift(1).fillna(df["close"].iloc[0])
    df["high"] = df[["open", "close"]].max(axis=1) + 0.0001
    df["low"] = df[["open", "close"]].min(axis=1) - 0.0001
    df["volume"], df["spread"] = 100.0, 8.0
    return df


def test_structure_bias():
    assert ind.structure_bias(_zigzag(+1)) == "BULL"
    assert ind.structure_bias(_zigzag(-1)) == "BEAR"
    assert ind.structure_bias(candles(20)) == "RANGE"


def test_closed_bars_drops_forming():
    df = candles(10)
    assert len(ind.closed_bars(df)) == 9


def test_round_down_never_up():
    assert round_down_to_step(0.0399, 0.01) == 0.03
    assert round_down_to_step(0.1 + 0.2, 0.1) == pytest.approx(0.3)


def test_percent_sizing_uses_equity():
    # equity 10_000, risk 1% = 100; SL 50 pips (0.0050) = 500 ticks * $1 per lot-tick => $500 loss/lot => 0.20 lots
    cfg = RiskParams(size_mode="PERCENT", risk_percent=1.0)
    r = position_size(cfg, 10_000, 1.1000, 1.0950, SPEC)
    assert r.ok and r.volume == 0.2 and r.risk_money == pytest.approx(100.0)
    # same balance, lower equity -> smaller size
    assert position_size(cfg, 5_000, 1.1000, 1.0950, SPEC).volume == 0.1


def test_sizing_refuses_to_round_up_over_budget():
    cfg = RiskParams(size_mode="PERCENT", risk_percent=0.05)
    r = position_size(cfg, 1_000, 1.1000, 1.0950, SPEC)   # budget $0.50, min lot risk = $5
    assert not r.ok and "minimum" in r.reason


def test_fixed_lot_validation():
    assert position_size(RiskParams(size_mode="FIXED", fixed_lot=0.057), 1000, 1.1, 1.09, SPEC).volume == 0.05
    assert not position_size(RiskParams(size_mode="FIXED", fixed_lot=0.001), 1000, 1.1, 1.09, SPEC).ok


def test_auto_mode_respects_exposure_and_margin_caps():
    cfg = RiskParams(size_mode="AUTO", auto_risk_percent=2.0, max_risk_per_trade_pct=1.0, max_total_lots=0.3)
    r = position_size(cfg, 100_000, 1.1, 1.095, SPEC, free_margin=100_000, open_lots=0.2)
    assert r.ok and r.volume == 0.1                         # exposure cap leaves 0.1 lot
    r2 = position_size(RiskParams(size_mode="AUTO", auto_risk_percent=1.0, max_risk_per_trade_pct=1.0, max_total_lots=50), 100_000, 1.1, 1.095, SPEC, free_margin=1000)
    assert r2.volume == 0.3                                 # 30% of $1000 free margin / $1000 per lot


def state(**kw):
    base = dict(equity=10_000, balance=10_000, free_margin=9_000)
    base.update(kw)
    return AccountState(**base)


def entry(sl=1.0950, tp=1.1100, d="BUY"):
    return EntryIntent(d, sl=sl, tp=tp)


def test_risk_engine_accepts_valid_trade():
    cfg = RiskParams(max_risk_per_trade_pct=1.0)
    assert check_entry(state(), cfg, SPEC, "EURUSD", entry(), 1.1000, 0.2, 10).ok


def test_risk_engine_rejects_each_violation():
    cfg = RiskParams(max_risk_per_trade_pct=1.0, max_spread_points=20)
    def reasons(**over):
        args = dict(state=state(), cfg=cfg, spec=SPEC, symbol="EURUSD", intent=entry(), entry_price=1.1, volume=0.2, spread_points=10)
        args.update(over)
        return " ".join(check_entry(**args).reasons)
    assert "missing Stop Loss" in reasons(intent=EntryIntent("BUY", sl=0))
    assert "wrong side" in reasons(intent=entry(sl=1.105))
    assert "stop level" in reasons(intent=entry(sl=1.09999))
    assert "spread" in reasons(spread_points=50)
    assert "per-trade max" in reasons(volume=0.5)
    assert "volume outside" in reasons(volume=0.001)
    assert "lot step" in reasons(volume=0.015)
    assert "free margin" in reasons(state=state(free_margin=100))
    assert "netting" in reasons(state=state(margin_mode="NETTING", positions=[("EURUSD", PositionView("1", "BUY", 0.1, 1.1, 1.09, 0), 50.0)]))


def test_risk_engine_position_and_exposure_limits():
    pos = [("EURUSD", PositionView(str(i), "BUY", 0.1, 1.1, 1.09, 0), 10.0) for i in range(3)]
    cfg = RiskParams(max_positions=3, max_orders_per_symbol=3, max_total_lots=0.31, max_risk_per_trade_pct=5)
    out = check_entry(state(positions=pos), cfg, SPEC, "EURUSD", entry(), 1.1, 0.1, 10)
    assert not out.ok and any("simultaneous" in r for r in out.reasons) and any("instrument" in r for r in out.reasons)
    cfg2 = RiskParams(max_total_open_risk_pct=1.0, max_risk_per_trade_pct=5)
    out2 = check_entry(state(positions=[("GBPUSD", PositionView("9", "BUY", 0.1, 1.2, 1.19, 0), 95.0)]), cfg2, SPEC, "EURUSD", entry(), 1.1, 0.1, 10)
    assert any("total open risk" in r for r in out2.reasons)


def test_daily_loss_and_drawdown_breaches():
    cfg = RiskParams(max_daily_loss_pct=3, max_drawdown_pct=10)
    assert account_breaches(state(equity=9_800, day_start_equity=10_000, peak_equity=10_000), cfg) == []
    assert any("daily" in b for b in account_breaches(state(equity=9_650, day_start_equity=10_000, peak_equity=10_000), cfg))
    assert any("drawdown" in b for b in account_breaches(state(equity=8_900, day_start_equity=8_900, peak_equity=10_000), cfg))
    out = check_entry(state(equity=9_650, day_start_equity=10_000, peak_equity=10_000), RiskParams(max_daily_loss_pct=3.0, max_risk_per_trade_pct=5),
                      SPEC, "EURUSD", entry(), 1.1, 0.1, 10)
    assert not out.ok and any("daily" in r for r in out.reasons)


def test_symbol_canonicalisation():
    assert canonicalize("EURUSDm") == ("EURUSD", "FOREX")
    assert canonicalize("XAUUSDz") == ("XAUUSD", "METALS")
    assert canonicalize("GBPJPY.") == ("GBPJPY", "FOREX")
    assert canonicalize("Volatility 75 Index") == ("Volatility 75 Index", "SYNTHETIC")
    assert canonicalize("BTCUSD")[1] == "CRYPTO"
    assert find_symbol(["EURUSDm", "GBPUSDm"], "EURUSD") == "EURUSDm"
    assert find_symbol(["EURUSD"], "XAUUSD") is None
