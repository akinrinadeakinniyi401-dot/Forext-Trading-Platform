from datetime import timedelta

import pytest
from sqlalchemy import select

from app.analysis.market_cache import cache
from app.core.config import reset_settings_cache
from app.database.models import (OpenPosition, RiskConfig, TerminalInstance, TradeCommand, TradeExecution, TradeHistory,
                                 TradingAccount, UserStrategyConfig, VpsServer, Job)
from app.database.session import run_sync, utcnow
from app.execution import service as execution
from app.monitoring.agent_sync import process_sync
from app.orchestrator import scheduler
from app.subscriptions import service as subs
from app.core.settings_store import set_setting
from tests import scenarios as sc
from tests.helpers import add_instrument, make_active_account, make_server, make_user

LOT = 0.05


def setup_account(s, tid=10, strategy="momentum_scalping", symbol="EURUSD", sub=True, server=None, magic=5000001, login="11112222", size_mode="FIXED"):
    srv = server or make_server(s, f"S{tid}", cap=3)
    u = make_user(s, tid)
    if sub:
        subs.activate(s, u, 30, 111)
    acct, term = make_active_account(s, u, srv, login=login, magic=magic)
    add_instrument(s, acct, symbol)
    s.add(UserStrategyConfig(account_id=acct.id, broker_symbol=symbol, strategy_id=strategy, timeframe="M5"))
    r = s.scalar(select(RiskConfig).where(RiskConfig.account_id == acct.id))
    r.size_mode, r.fixed_lot, r.max_total_lots, r.max_orders_per_symbol, r.max_positions = size_mode, LOT, 5.0, 5, 10
    return acct.id, srv.id, term.id


def feed(acct_id, symbol="EURUSD", scenario=sc.momentum_up):
    df, htf = scenario()
    cache.update_rates(acct_id, symbol, "M5", df.values.tolist())
    cache.update_rates(acct_id, symbol, "M15", htf.values.tolist())
    c = float(df["close"].iloc[-1])
    cache.update_tick(acct_id, symbol, c - 0.00004, c + 0.00004)
    return df


def cycle():
    snaps = run_sync(scheduler.build_snapshots, write=False)
    log = []
    plans = scheduler.evaluate_all(snaps, cache, log)
    stats = run_sync(scheduler.apply_plans, plans) if plans else {}
    return plans, stats, log


def commands():
    return run_sync(lambda s: s.query(TradeCommand).order_by(TradeCommand.created_at).all(), write=False)


def test_cycle_queues_protected_entries_once_per_signal():
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    plans, stats, _ = cycle()
    cmds = commands()
    assert stats["opened"] == 3 and len(cmds) == 3
    for c in cmds:
        assert c.kind == "OPEN" and c.direction == "BUY" and c.sl and 0 < c.sl < 1.2 and c.volume == LOT and c.status == "QUEUED"
        assert c.account_id == acct_id and c.strategy_id == "momentum_scalping"
        assert c.idempotency_key.startswith(f"E:{acct_id}:momentum_scalping:EURUSD:")
    assert len({c.idempotency_key for c in cmds}) == 3
    cycle(); cycle()                                                  # same bar again: no duplicates
    assert len(commands()) == 3


def test_dispatch_goes_only_to_the_assigned_server_and_is_redelivered_safely():
    acct_id, srv_id, term_id = run_sync(setup_account)
    other = run_sync(lambda s: make_server(s, "other", cap=2).id)
    feed(acct_id)
    cycle()
    first = run_sync(execution.dispatch_for_server, srv_id)
    assert len(first) == 3 and all(c["terminal_id"] == term_id and c["account_id"] == acct_id for c in first)
    assert run_sync(execution.dispatch_for_server, other) == []
    assert run_sync(execution.dispatch_for_server, srv_id) == []                 # not redelivered immediately
    def age(s):
        for c in s.query(TradeCommand):
            c.dispatched_at = utcnow() - timedelta(seconds=30)
    run_sync(age)
    again = run_sync(execution.dispatch_for_server, srv_id)
    assert {c["command_id"] for c in again} == {c["command_id"] for c in first}   # same ids -> EA replays, never double-trades
    assert all(c["magic"] == 5000001 and len(c["comment"]) == 12 for c in again)


def test_dispatch_refuses_corrupted_assignment():
    acct_id, srv_id, term_id = run_sync(setup_account)
    other_acct, other_srv, _ = run_sync(lambda s: setup_account(s, tid=11, login="33334444", magic=5000002, server=s.get(VpsServer, srv_id)))
    feed(acct_id)
    cycle()
    def corrupt(s):
        other_term = s.get(TradingAccount, other_acct).terminal_id
        for c in s.query(TradeCommand):
            c.terminal_id = other_term              # command now points at ANOTHER user's terminal
    run_sync(corrupt)
    assert run_sync(execution.dispatch_for_server, srv_id) == []


def exec_result(cmd_id, **kw):
    base = {"command_id": cmd_id, "ok": True, "ticket": "9001", "deal": "5001", "price": 1.1005, "volume": LOT, "sl": 1.09, "tp": 0.0}
    base.update(kw)
    return base


def test_results_are_verified_and_duplicate_results_ignored():
    acct_id, srv_id, _ = run_sync(setup_account)
    feed(acct_id)
    cycle()
    ids = [c["command_id"] for c in run_sync(execution.dispatch_for_server, srv_id)]
    def apply(s):
        execution.handle_result(s, exec_result(ids[0]), srv_id)
        execution.handle_result(s, exec_result(ids[0], ticket="7777"), srv_id)               # duplicate delivery
        execution.handle_result(s, exec_result(ids[1], ticket=None), srv_id)                  # "success" without a ticket
        execution.handle_result(s, exec_result(ids[2], ok=False, error="No money", ticket=None), srv_id)
        execution.handle_result(s, exec_result(ids[2], ok=True), "another-server")            # wrong server cannot complete it
    run_sync(apply)
    by = {c.id: c for c in commands()}
    assert by[ids[0]].status == "EXECUTED" and run_sync(lambda s: [e.ticket for e in s.query(TradeExecution).all()], write=False) == ["9001"]
    assert by[ids[1]].status == "UNKNOWN" and "reconciliation" in by[ids[1]].error      # never assume success
    assert by[ids[2]].status == "FAILED" and by[ids[2]].error == "No money"


def test_missing_stop_loss_on_filled_position_triggers_correction():
    acct_id, srv_id, _ = run_sync(setup_account)
    feed(acct_id)
    cycle()
    cid = run_sync(execution.dispatch_for_server, srv_id)[0]["command_id"]
    run_sync(lambda s: execution.handle_result(s, exec_result(cid, sl=0.0), srv_id))
    fix = [c for c in commands() if c.idempotency_key == f"fixsl:{cid}"]
    assert fix and fix[0].kind == "MODIFY" and fix[0].sl and fix[0].source == "SYSTEM"


def test_unanswered_open_becomes_unknown_then_lookup_resolves_it():
    acct_id, srv_id, _ = run_sync(setup_account)
    feed(acct_id)
    cycle()
    ids = [c["command_id"] for c in run_sync(execution.dispatch_for_server, srv_id)]
    def expire(s):
        for c in s.query(TradeCommand):
            c.expires_at = utcnow() - timedelta(seconds=1)
        return execution.expire_commands(s)
    assert run_sync(expire) == 3
    cmds = {c.id: c for c in commands()}
    assert all(cmds[i].status == "UNKNOWN" for i in ids)
    lookups = [c for c in cmds.values() if c.kind == "LOOKUP"]
    assert len(lookups) == 3
    out = run_sync(execution.dispatch_for_server, srv_id)
    lk = {c["command_id"]: c for c in out if c["kind"] == "LOOKUP"}
    assert len(lk) == 3 and all(c["lookup_comment"] for c in lk.values())
    # one order was actually placed, two were not
    cmds_by_lookup = {c.payload["lookup_for"]: c.id for c in lookups}
    def answer(s):
        execution.handle_result(s, {"command_id": cmds_by_lookup[ids[0]], "ok": True, "found": True, "ticket": "42", "price": 1.1, "volume": LOT, "deal": "1"}, srv_id)
        for i in ids[1:]:
            execution.handle_result(s, {"command_id": cmds_by_lookup[i], "ok": True, "found": False}, srv_id)
    run_sync(answer)
    final = {c.id: c.status for c in commands()}
    assert final[ids[0]] == "EXECUTED" and final[ids[1]] == "FAILED" and final[ids[2]] == "FAILED"


def test_queued_commands_expire_without_dispatch():
    acct_id, srv_id, _ = run_sync(setup_account)
    feed(acct_id)
    cycle()
    def expire(s):
        for c in s.query(TradeCommand):
            c.expires_at = utcnow() - timedelta(seconds=1)
        execution.expire_commands(s)
    run_sync(expire)
    assert {c.status for c in commands()} == {"EXPIRED"} and run_sync(execution.dispatch_for_server, srv_id) == []


# ------------------------------------------------------------------ gating
@pytest.mark.parametrize("mutate,expect_reason", [
    (lambda s, a: setattr(s.get(TradingAccount, a), "trading_status", "PAUSED"), "PAUSED"),
    (lambda s, a: setattr(s.get(TradingAccount, a), "trading_status", "OFF"), "OFF"),
    (lambda s, a: setattr(s.get(TradingAccount, a), "is_demo", False), "DEMO mode"),
    (lambda s, a: setattr(s.get(TradingAccount, a), "is_demo", None), "verified"),
    (lambda s, a: setattr(s.get(TradingAccount, a), "status", "DISCONNECTED"), "DISCONNECTED"),
    (lambda s, a: set_setting(s, "trading_halt", {"active": True, "reason": "x", "at": "now"}), "emergency"),
    (lambda s, a: [setattr(x, "expiry_date", utcnow() - timedelta(days=1)) for x in s.query(__import__("app.database.models", fromlist=["x"]).Subscription)], "subscription"),
])
def test_no_new_entries_when_gate_closed(mutate, expect_reason):
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    run_sync(lambda s: mutate(s, acct_id))
    cycle()
    assert commands() == []
    ok, why = run_sync(lambda s: execution.can_open_new(s, s.get(TradingAccount, acct_id)), write=False)
    assert not ok and expect_reason.lower() in why.lower()


def test_queue_open_enforces_gates_even_if_called_directly():
    from app.strategies.base import EntryIntent
    acct_id, _, _ = run_sync(setup_account)
    run_sync(lambda s: setattr(s.get(TradingAccount, acct_id), "trading_status", "PAUSED"))
    cmd, why = run_sync(lambda s: execution.queue_open(s, s.get(TradingAccount, acct_id), "EURUSD", EntryIntent("BUY", sl=1.0), 0.01, "x", "k1"))
    assert cmd is None
    run_sync(lambda s: setattr(s.get(TradingAccount, acct_id), "trading_status", "ACTIVE"))
    cmd2, why2 = run_sync(lambda s: execution.queue_open(s, s.get(TradingAccount, acct_id), "EURUSD", EntryIntent("BUY", sl=0.0), 0.01, "x", "k2"))
    assert cmd2 is None and "Stop Loss" in why2


def test_stale_market_data_blocks_trading(monkeypatch):
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    monkeypatch.setenv("MARKET_DATA_MAX_AGE_SECONDS", "0")
    reset_settings_cache()
    import time; time.sleep(0.05)
    cycle()
    assert commands() == []


def test_live_mode_blocks_draft_strategy_but_demo_allows_it(monkeypatch):
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    monkeypatch.setenv("TRADING_MODE", "live")
    reset_settings_cache()
    cycle()
    assert commands() == []                                          # demo account, live platform: DRAFT strategy still refused
    monkeypatch.setenv("TRADING_MODE", "demo")
    reset_settings_cache()
    cycle()
    assert len(commands()) == 3


def test_risk_limits_enforced_by_backend():
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    run_sync(lambda s: setattr(s.scalar(select(RiskConfig)), "max_spread_points", 1.0))
    _, _, log = cycle()
    assert commands() == [] and any("spread" in m for _, _, m in log)
    run_sync(lambda s: (setattr(s.scalar(select(RiskConfig)), "max_spread_points", 40.0), setattr(s.scalar(select(RiskConfig)), "max_total_lots", 0.11)))
    cycle()
    assert len(commands()) == 2                                       # only 2 x 0.05 lot fit under 0.11 total exposure


def test_daily_loss_limit_suspends_trading_and_notifies():
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    run_sync(lambda s: (setattr(s.get(TradingAccount, acct_id), "equity", 9_500.0), setattr(s.scalar(select(RiskConfig)), "day_start_equity", 10_000.0)))
    _, stats, _ = cycle()
    assert stats["suspended"] == 1 and commands() == []
    acct = run_sync(lambda s: s.get(TradingAccount, acct_id), write=False)
    assert acct.trading_status == "SUSPENDED" and "daily loss" in acct.suspend_reason
    assert any("TRADING SUSPENDED" in j.payload["text"] for j in run_sync(lambda s: s.query(Job).all(), write=False))


def test_one_accounts_failure_does_not_stop_others(monkeypatch):
    a1, _, _ = run_sync(lambda s: setup_account(s, tid=21, magic=5000011, login="10000001"))
    a2, _, _ = run_sync(lambda s: setup_account(s, tid=22, magic=5000012, login="10000002"))
    feed(a1)
    feed(a2)
    original = scheduler.evaluate_account
    def flaky(snap, mcache, log=None):
        if snap.account_id == a1:
            raise RuntimeError("boom")
        return original(snap, mcache, log)
    monkeypatch.setattr(scheduler, "evaluate_account", flaky)
    cycle()
    assert {c.account_id for c in commands()} == {a2}


def test_two_accounts_different_strategies_and_instruments_stay_isolated():
    a1, s1, t1 = run_sync(lambda s: setup_account(s, tid=31, magic=5000021, login="20000001", symbol="EURUSD", strategy="momentum_scalping"))
    a2, s2, t2 = run_sync(lambda s: setup_account(s, tid=32, magic=5000022, login="20000002", symbol="XAUUSD", strategy="retest_trading"))
    feed(a1)
    df, _ = sc.retest_up()
    cache.update_rates(a2, "XAUUSD", "M5", df.values.tolist())
    c = float(df["close"].iloc[-1])
    cache.update_tick(a2, "XAUUSD", c - 0.00004, c + 0.00004)
    cycle()
    by_acct = {}
    for c_ in commands():
        by_acct.setdefault(c_.account_id, []).append(c_)
    assert {x.symbol for x in by_acct[a1]} == {"EURUSD"} and {x.strategy_id for x in by_acct[a1]} == {"momentum_scalping"}
    assert {x.symbol for x in by_acct[a2]} == {"XAUUSD"} and {x.strategy_id for x in by_acct[a2]} == {"retest_trading"}
    assert all(x.terminal_id == t1 and x.server_id == s1 for x in by_acct[a1])
    assert all(x.terminal_id == t2 and x.server_id == s2 for x in by_acct[a2])
    assert {x.idempotency_key.split(":")[1] for x in commands()} == {a1, a2}


def test_pending_orders_count_toward_exposure_before_they_fill():
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    run_sync(lambda s: setattr(s.scalar(select(RiskConfig)), "max_total_lots", 0.1))
    cycle()
    assert len(commands()) == 2
    cycle()                                                           # in-flight orders still occupy the exposure budget
    assert len(commands()) == 2


# ------------------------------------------------------------------ management
def add_position(acct_id, ticket="500", profit=500.0, sl=None, strategy="momentum_scalping", price=1.1, comment=""):
    def go(s):
        s.add(OpenPosition(account_id=acct_id, ticket=ticket, symbol="EURUSD", direction="BUY", volume=0.1, open_price=price,
                           sl=sl or price - 0.003, tp=None, profit=profit, strategy_id=strategy, open_time=utcnow() - timedelta(hours=1), comment=comment))
    run_sync(go)


def test_basket_target_closes_positions_even_when_trading_paused():
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    add_position(acct_id)
    run_sync(lambda s: setattr(s.get(TradingAccount, acct_id), "trading_status", "PAUSED"))
    cycle()
    kinds = [(c.kind, c.source) for c in commands()]
    assert ("CLOSE", "STRATEGY") in kinds and all(k == "CLOSE" for k, _ in kinds)        # management continues, no new entries


def test_expiry_policy_controls_management_of_existing_positions():
    acct_id, _, _ = run_sync(setup_account)
    feed(acct_id)
    add_position(acct_id)
    run_sync(lambda s: [setattr(x, "expiry_date", utcnow() - timedelta(days=1)) for x in s.query(__import__("app.database.models", fromlist=["x"]).Subscription)])
    cycle()
    assert [c.kind for c in commands()] == ["CLOSE"]                                      # STOP_NEW_ONLY: exits still managed
    run_sync(lambda s: (s.query(TradeCommand).delete(), set_setting(s, "expiry_policy", "BROKER_SIDE_ONLY")))
    cycle()
    assert commands() == []                                                              # positions left to broker-side SL/TP


def test_strategy_cannot_loosen_or_remove_stop_loss():
    acct_id, _, _ = run_sync(setup_account)
    add_position(acct_id, sl=1.0970)
    acct = lambda s: s.get(TradingAccount, acct_id)
    assert run_sync(lambda s: execution.queue_modify(s, acct(s), "500", "EURUSD", 1.0900, None, "m1"))[0] is None   # looser
    assert run_sync(lambda s: execution.queue_modify(s, acct(s), "500", "EURUSD", 0.0, None, "m2"))[0] is None      # removal
    assert run_sync(lambda s: execution.queue_modify(s, acct(s), "500", "EURUSD", 1.0990, None, "m3"))[0] is not None  # tighter OK
    assert run_sync(lambda s: execution.queue_modify(s, acct(s), "500", "EURUSD", 1.0900, None, "m4", source="USER"))[0] is not None


# ------------------------------------------------------------------ reconciliation
def terminal_report(term_id, positions=None, history=None, **extra):
    rep = {"terminal_id": term_id, "status": "ACTIVE", "account": {"balance": 1000, "equity": 1010, "margin": 5, "free_margin": 1005, "currency": "USD", "is_demo": True, "margin_mode": "HEDGING"},
           "positions": positions if positions is not None else []}
    if history:
        rep["history"] = history
    rep.update(extra)
    return {"terminals": [rep]}


def test_positions_and_history_reconcile_with_broker_state():
    acct_id, srv_id, term_id = run_sync(setup_account)
    feed(acct_id)
    cycle()
    cid = run_sync(execution.dispatch_for_server, srv_id)[0]["command_id"]
    comment = cid.replace("-", "")[:12]
    pos = lambda t, **k: {"ticket": t, "symbol": "EURUSD", "direction": "BUY", "volume": 0.05, "open_price": 1.1, "sl": 1.09, "tp": 0.0, "open_time": 1_700_000_000,
                          "profit": 3.0, "swap": 0, "commission": -0.2, "magic": 5000001, "comment": comment, **k}
    sync = lambda rep: run_sync(lambda s: process_sync(s, s.get(VpsServer, srv_id), rep))
    sync(terminal_report(term_id, [pos("A1"), pos("A2", comment="", magic=0)]))
    rows = {p.ticket: p for p in run_sync(lambda s: s.query(OpenPosition).all(), write=False)}
    assert set(rows) == {"A1", "A2"} and rows["A1"].strategy_id == "momentum_scalping" and rows["A2"].strategy_id is None
    sync(terminal_report(term_id, [pos("A1")], history=[{"ticket": "A2", "symbol": "EURUSD", "direction": "BUY", "volume": 0.05, "open_price": 1.1, "close_price": 1.101,
                                                         "open_time": 1_700_000_000, "close_time": 1_700_000_900, "profit": 5.0, "swap": 0, "commission": -0.2, "magic": 0, "comment": ""}]))
    assert {p.ticket for p in run_sync(lambda s: s.query(OpenPosition).all(), write=False)} == {"A1"}          # closed at broker -> removed
    sync(terminal_report(term_id, [pos("A1")], history=[{"ticket": "A2", "symbol": "EURUSD", "direction": "BUY", "volume": 0.05, "open_price": 1.1, "close_price": 1.101,
                                                         "open_time": 1_700_000_000, "close_time": 1_700_000_900, "profit": 5.0, "swap": 0, "commission": 0, "magic": 0, "comment": ""}]))
    assert run_sync(lambda s: s.query(TradeHistory).count(), write=False) == 1                                  # history deduplicated
    acct = run_sync(lambda s: s.get(TradingAccount, acct_id), write=False)
    assert acct.equity == 1010 and acct.margin_free == 1005


def test_unprotected_position_gets_stop_loss_restored_during_reconcile():
    acct_id, srv_id, term_id = run_sync(setup_account)
    feed(acct_id)
    cycle()
    cid = run_sync(execution.dispatch_for_server, srv_id)[0]["command_id"]
    naked = {"ticket": "N1", "symbol": "EURUSD", "direction": "BUY", "volume": 0.05, "open_price": 1.1, "sl": 0.0, "tp": 0.0, "open_time": 1, "profit": 0, "swap": 0,
             "commission": 0, "magic": 5000001, "comment": cid.replace("-", "")[:12]}
    run_sync(lambda s: process_sync(s, s.get(VpsServer, srv_id), terminal_report(term_id, [naked])))
    fixes = [c for c in commands() if c.idempotency_key.startswith("fixsl:")]
    assert fixes and fixes[0].ticket == "N1" and fixes[0].sl > 0


def test_symbols_synced_with_canonical_mapping_and_subscriptions_returned():
    acct_id, srv_id, term_id = run_sync(setup_account)
    syms = [{"name": "EURUSDm", "digits": 5, "point": 1e-5, "tick_size": 1e-5, "tick_value": 1.0, "contract_size": 100000, "min_lot": 0.01, "max_lot": 100, "lot_step": 0.01, "stops_level": 10, "margin_per_lot": 1000, "trade_allowed": True},
            {"name": "Volatility 75 Index", "digits": 2, "point": 0.01, "tick_size": 0.01, "tick_value": 0.1, "contract_size": 1, "min_lot": 0.001, "max_lot": 10, "lot_step": 0.001, "stops_level": 0, "margin_per_lot": 5, "trade_allowed": True}]
    resp = run_sync(lambda s: process_sync(s, s.get(VpsServer, srv_id), terminal_report(term_id, symbols=syms)))
    from app.database.models import AccountInstrument
    got = {i.broker_symbol: (i.canonical_symbol, i.category) for i in run_sync(lambda s: s.query(AccountInstrument).all(), write=False)}
    assert got["EURUSDm"] == ("EURUSD", "FOREX") and got["Volatility 75 Index"][1] == "SYNTHETIC"
    sub = resp["subscriptions"][term_id]
    assert sub["symbols"][0]["symbol"] == "EURUSD" and set(sub["symbols"][0]["timeframes"]) == {"M5", "M15"} and sub["want_symbols"] is False
    assert resp["terminals"][0]["action"] == "run" and resp["terminals"][0]["account_id"] == acct_id


def test_disconnected_terminal_blocks_orders_and_recovers():
    acct_id, srv_id, term_id = run_sync(setup_account)
    feed(acct_id)
    sync = lambda rep: run_sync(lambda s: process_sync(s, s.get(VpsServer, srv_id), rep))
    sync({"terminals": [{"terminal_id": term_id, "status": "DISCONNECTED"}]})
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "DISCONNECTED"
    cycle()
    assert commands() == []                                          # no orders to a disconnected terminal
    sync(terminal_report(term_id))
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE"
    jobs = [j.payload["text"] for j in run_sync(lambda s: s.query(Job).all(), write=False)]
    assert any("CONNECTION LOST" in t for t in jobs) and any("CONNECTION RESTORED" in t for t in jobs)
