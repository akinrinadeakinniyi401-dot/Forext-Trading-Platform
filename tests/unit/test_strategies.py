import numpy as np
import pytest

from app.strategies import selector
from app.strategies.base import PositionView
from app.strategies.registry import STRATEGIES, usable
from tests import scenarios as sc


def pos(direction="BUY", price=1.1, sl=1.09, profit=0.0, ticket="1", strategy="momentum_scalping", opened=0, volume=0.1):
    return PositionView(ticket, direction, volume, price, sl, 0.0, profit, strategy, opened)


# ------------------------------------------------------------------ momentum
def test_momentum_buy_entry_modes():
    df, htf = sc.momentum_up()
    m = STRATEGIES["momentum_scalping"]
    c = sc.ctx(df, {"M15": htf})
    d = m.decide(c, {"entry_mode": "SIMULTANEOUS", "simultaneous_count": 3})
    assert [e.direction for e in d.entries] == ["BUY"] * 3 and {e.sl for e in d.entries} == {d.entries[0].sl}
    assert d.entries[0].sl < c.ask                                   # protective stop below a BUY
    assert [e.entry_index for e in d.entries] == [0, 1, 2]
    assert d.tag == str(int(df["time"].iloc[-2]))                    # keyed to the last CLOSED bar
    d2 = m.decide(c, {"entry_mode": "SEQUENTIAL"})
    assert len(d2.entries) == 1
    d3 = m.decide(c, {"entry_mode": "PYRAMID"})
    assert len(d3.entries) == 1


def test_momentum_sell_entry():
    df, htf = sc.momentum_down()
    d = STRATEGIES["momentum_scalping"].decide(sc.ctx(df, {"M15": htf}), {})
    assert d.entries and all(e.direction == "SELL" and e.sl > 0 for e in d.entries)


def test_momentum_sequential_and_pyramid_additions():
    df, htf = sc.momentum_up()
    m = STRATEGIES["momentum_scalping"]
    c = sc.ctx(df, {"M15": htf})
    first = pos(price=c.ask, sl=c.ask - 0.003, opened=int(df["time"].iloc[-3]))
    c1 = sc.ctx(df, {"M15": htf}, positions=[first])
    assert len(m.decide(c1, {"entry_mode": "SEQUENTIAL", "max_entries": 3}).entries) == 1
    assert m.decide(c1, {"entry_mode": "PYRAMID", "max_entries": 3}).entries == []            # price has not moved in our favour yet
    far = pos(price=c.ask - 0.004, sl=c.ask - 0.007, opened=int(df["time"].iloc[-3]))
    assert len(m.decide(sc.ctx(df, {"M15": htf}, positions=[far]), {"entry_mode": "PYRAMID", "max_entries": 3}).entries) == 1
    capped = [pos(price=c.ask, ticket=str(i), opened=1) for i in range(3)]
    assert m.decide(sc.ctx(df, {"M15": htf}, positions=capped), {"entry_mode": "SEQUENTIAL", "max_entries": 3}).entries == []


def test_momentum_blocked_on_netting_and_wide_spread_and_short_data():
    df, htf = sc.momentum_up()
    m = STRATEGIES["momentum_scalping"]
    assert m.decide(sc.ctx(df, {"M15": htf}, margin_mode="NETTING"), {}).entries == []
    assert m.decide(sc.ctx(df, {"M15": htf}, spread_points=200), {}).entries == []
    assert m.decide(sc.ctx(df.iloc[:20], {"M15": htf}), {}).no_trade


def test_momentum_basket_exit_and_profit_protection():
    df, htf = sc.momentum_up()
    m = STRATEGIES["momentum_scalping"]
    c = sc.ctx(df, {"M15": htf})
    risk_per = 0.003 / 0.00001 * 1.0 * 0.1        # $30 per position
    winners = [pos(price=c.ask - 0.01, sl=c.ask - 0.013, profit=risk_per * 3, ticket=str(i)) for i in range(2)]
    d = m.decide(sc.ctx(df, {"M15": htf}, positions=winners), {"basket_target_r": 2.5})
    assert {a.kind for a in d.actions} == {"CLOSE"} and len(d.actions) == 2
    # profit protection: 1R reached -> SL moved up (never down)
    prot = [pos(price=c.ask - 0.004, sl=c.ask - 0.007, profit=risk_per * 1.2, ticket="9")]
    d2 = m.decide(sc.ctx(df, {"M15": htf}, positions=prot), {"basket_target_r": 9, "exit_on_ema_cross": False, "exit_on_opposite_impulse": False})
    mods = [a for a in d2.actions if a.kind == "MODIFY"]
    assert mods and mods[0].new_sl > prot[0].sl
    locked = [pos(price=c.ask - 0.004, sl=c.ask + 0.01, profit=risk_per * 1.2, ticket="9")]   # already tighter than the lock level
    d3 = m.decide(sc.ctx(df, {"M15": htf}, positions=locked), {"basket_target_r": 9, "exit_on_ema_cross": False, "exit_on_opposite_impulse": False})
    assert [a for a in d3.actions if a.kind == "MODIFY"] == []


def test_momentum_is_draft_with_undefined_owner_spec():
    m = STRATEGIES["momentum_scalping"]
    assert m.status == "DRAFT" and len(m.spec["owner_spec_items_pending"]) == 12


# ------------------------------------------------------------------ trend
def test_trend_following_pullback_entries_are_in_trend_direction():
    m15, h1 = sc.trend_data()
    t = STRATEGIES["trend_following"]
    hits = []
    for end in range(300, len(m15), 3):
        sub = m15.iloc[:end + 1]
        hsub = h1[h1["time"] <= sub["time"].iloc[-1]]
        if len(hsub) < 115:
            continue
        d = t.decide(sc.ctx(sub, {"H1": hsub}, tf="M15"), {})
        hits += [(e, sub["close"].iloc[-1]) for e in d.entries]
    assert hits, "expected at least one pullback entry in a trending series"
    for e, price in hits:
        assert e.direction == "BUY" and e.sl < price < e.tp
        assert e.tp - price == pytest.approx(2.0 * (price - e.sl), rel=0.05)    # rr = 2


def test_trend_manages_existing_position_and_does_not_add():
    m15, h1 = sc.trend_data()
    t = STRATEGIES["trend_following"]
    p = pos(price=float(m15["close"].iloc[-1]) - 0.004, sl=float(m15["close"].iloc[-1]) - 0.006, strategy="trend_following")
    d = t.decide(sc.ctx(m15, {"H1": h1}, positions=[p], tf="M15"), {})
    assert d.entries == []


# ------------------------------------------------------------------ breakout
def test_breakout_entry_staged_targets_and_filters():
    df, hi = sc.breakout_up()
    b = STRATEGIES["breakout_trading"]
    d = b.decide(sc.ctx(df), {"max_spread_atr_frac": 0.9})
    assert len(d.entries) == 2 and all(e.direction == "BUY" for e in d.entries)
    ask = sc.ctx(df).ask
    assert d.entries[0].sl < ask < d.entries[0].tp < d.entries[1].tp          # SL = clamped distance toward range midpoint
    assert ask - d.entries[0].sl <= 3.0 * 0.0006 + 1e-9                        # capped (sl_atr_cap) relative to ATR
    assert b.decide(sc.ctx(df), {}).entries == []                                            # default spread filter rejects
    weak = df.copy()
    weak.loc[weak.index[-2], "volume"] = 50.0                                                 # volume filter: false breakout
    assert b.decide(sc.ctx(weak), {"max_spread_atr_frac": 0.9}).entries == []
    d1 = b.decide(sc.ctx(df, margin_mode="NETTING"), {"max_spread_atr_frac": 0.9})
    assert len(d1.entries) == 1                                                               # netting-aware: single position


def test_breakout_needs_consolidation():
    rng = np.random.default_rng(2)
    wild = sc.mk(1.10 + np.cumsum(rng.normal(0, 0.003, 120)), rng=0.002)
    assert STRATEGIES["breakout_trading"].decide(sc.ctx(wild), {"max_spread_atr_frac": 5}).entries == []


# ------------------------------------------------------------------ retest
def test_retest_entry_after_breakout_and_one_trade_per_event():
    df, hi = sc.retest_up()
    r = STRATEGIES["retest_trading"]
    d = r.decide(sc.ctx(df), {})
    assert len(d.entries) == 1 and d.entries[0].direction == "BUY" and d.entries[0].sl < hi < d.entries[0].tp
    assert d.tag.startswith("brk")
    again = r.decide(sc.ctx(df), {})
    assert again.tag == d.tag                                                                   # stable id -> idempotency key dedupes


def test_retest_invalidated_when_price_closes_back_through_level():
    df, hi = sc.retest_up()
    broken = df.copy()
    broken.loc[broken.index[-4], "close"] = hi - 0.0005
    assert STRATEGIES["retest_trading"].decide(sc.ctx(broken), {}).entries == []


def test_retest_no_setup_in_flat_market():
    assert STRATEGIES["retest_trading"].decide(sc.ctx(sc.rows_to_df(sc.flat(120))), {}).entries == []


# ------------------------------------------------------------------ selector
ALL = list(STRATEGIES)


def test_selector_returns_no_trade_in_quiet_market():
    d = selector.select_and_decide(sc.ctx(sc.rows_to_df(sc.flat(150))), STRATEGIES, ALL, {})
    assert d.no_trade and "NO TRADE" in d.reason and d.strategy_id == selector.AUTO_ID


def test_selector_picks_retest_in_breakout_retest_condition():
    df, _ = sc.retest_up()
    d = selector.select_and_decide(sc.ctx(df), STRATEGIES, ["retest_trading", "trend_following"], {})
    assert d.strategy_id == "retest_trading" and d.entries and "BREAKOUT_RETEST" in d.reason


def test_selector_picks_momentum_on_impulse():
    df, htf = sc.momentum_up()
    d = selector.select_and_decide(sc.ctx(df, {"M15": htf}), STRATEGIES, ["momentum_scalping"], {})
    assert d.strategy_id == "momentum_scalping" and len(d.entries) == 3


def test_selector_respects_enabled_strategies_and_existing_positions():
    df, htf = sc.momentum_up()
    assert selector.select_and_decide(sc.ctx(df, {"M15": htf}), STRATEGIES, ["trend_following"], {}).no_trade
    d = selector.select_and_decide(sc.ctx(df, {"M15": htf}, positions=[pos(strategy="other")]), STRATEGIES, ["momentum_scalping"], {})
    assert d.entries == [] and "existing position" in d.reason


def test_selector_conflicting_signals_mean_no_trade():
    class Up:
        id, name, status = "up", "Up", "ACTIVE"
        def decide(self, ctx, params):
            from app.strategies.base import Decision, EntryIntent
            return Decision("up", entries=[EntryIntent("BUY", sl=1.0)], tag="t")
    class Down(Up):
        id = "down"
        def decide(self, ctx, params):
            from app.strategies.base import Decision, EntryIntent
            return Decision("down", entries=[EntryIntent("SELL", sl=2.0)], tag="t")
    d = selector.select_and_decide(sc.ctx(sc.rows_to_df(sc.flat(10))), {"up": Up(), "down": Down()}, ["up", "down"], {})
    assert d.entries == [] and "conflicting" in d.reason


def test_selector_does_not_expose_draft_strategies():
    ids = selector.selected_strategy_ids(STRATEGIES, None, allow_draft=False)
    assert "momentum_scalping" not in ids and "trend_following" in ids


# ------------------------------------------------------------------ registry gating
def test_live_gating_rules():
    assert usable("DRAFT", "NOT_RUN", live=False)[0]                 # demo may run drafts
    assert not usable("DRAFT", "NOT_RUN", live=True)[0]
    assert not usable("TESTING", "PASSED", live=True)[0]
    assert not usable("ACTIVE", "NOT_RUN", live=True)[0]
    assert usable("ACTIVE", "PASSED", live=True)[0]
    assert not usable("DISABLED", "PASSED", live=False)[0]


def test_every_strategy_has_a_complete_specification():
    for s in STRATEGIES.values():
        for key in ("entry_conditions", "exit_conditions", "stop_loss", "take_profit", "max_orders", "supported_instruments"):
            assert s.spec.get(key), f"{s.id} missing {key}"
        assert s.id and s.name and s.version and s.supported_platforms and s.supported_timeframes
