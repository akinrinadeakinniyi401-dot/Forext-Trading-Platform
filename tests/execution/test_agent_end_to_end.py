"""Agent <-> backend end-to-end with a simulated terminal. Proves protocol, signing, isolation, idempotency and
reconciliation on the Python side. It does NOT prove behaviour of the real MQL EAs or brokers (needs demo accounts)."""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agent import worker as worker_mod
from agent.bridge import Bridge, BridgeTimeout
from agent.client import sign_request
from agent.config import AgentConfig
from agent.main import Agent
from app.accounts import service as accounts
from app.analysis.market_cache import cache
from app.core.security import derive_agent_secret
from app.database.models import (OpenPosition, TerminalInstance, TradeCommand, TradeHistory, TradingAccount, VpsServer, EncryptedCredential)
from app.database.session import run_sync
from app.main import app
from app.orchestrator import scheduler
from app.subscriptions import service as subs
from tests import scenarios as sc
from tests.execution.fake_terminal import FakeEA, FakeLauncher
from tests.helpers import add_instrument, make_user


class SignedClient:
    """Same signing as agent.client.BackendClient but over FastAPI's TestClient."""
    def __init__(self, tc, server_id, secret):
        self.tc, self.sid, self.secret, self.n = tc, server_id, secret, 0

    def post(self, path, payload):
        self.n += 1
        body = json.dumps(payload, separators=(",", ":")).encode()
        ts, nonce = str(time.time()), f"nonce-{self.n:010d}-x"
        h = {"X-Agent-Id": self.sid, "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sign_request(self.secret, "POST", path, ts, nonce, body)}
        r = self.tc.post(path, content=body, headers=h)
        if r.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("err", request=None, response=r)
        return r.json()


@pytest.fixture(autouse=True)
def fast_worker(monkeypatch):
    monkeypatch.setattr(worker_mod, "STATE_EVERY", 0.0)
    monkeypatch.setattr(worker_mod, "RATES_EVERY", 0.0)
    monkeypatch.setattr(worker_mod, "HISTORY_EVERY", 0.0)
    import time as _t
    real_sleep = _t.sleep

    class Shim:
        time = staticmethod(_t.time)
        monotonic = staticmethod(_t.monotonic)
        sleep = staticmethod(lambda s: real_sleep(min(s, 0.02)))
    monkeypatch.setattr(worker_mod, "time", Shim)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "agent_home"))
    from app.database.models import Base
    from app.database.session import get_engine
    Base.metadata.drop_all(get_engine())
    with TestClient(app) as tc:
        from app.vps_manager import service as vps
        token, _ = run_sync(lambda s: vps.create_enrollment_token(s, 111, "E2E"))
        info = tc.post("/api/agent/enroll", json={"token": token, "info": {"cpu_cores": 4, "ram_mb": 8192}}).json()
        sid = info["server_id"]
        run_sync(lambda s: (setattr(s.get(VpsServer, sid), "max_terminals", 2), setattr(s.get(VpsServer, sid), "approval_status", "APPROVED")))
        templates = tmp_path / "templates" / "MT5_exness"
        templates.mkdir(parents=True)
        (templates / "terminal64.exe").write_text("stub")
        cfg = AgentConfig(backend_url="https://x", server_id=sid, agent_secret=info["agent_secret"], terminals_root=str(tmp_path / "terminals"),
                          templates_root=str(tmp_path / "templates"), diagnostics_root=str(tmp_path / "diagnostics"))
        launcher = FakeLauncher()
        agent = Agent(cfg, SignedClient(tc, sid, info["agent_secret"]), launcher=launcher)
        yield tc, sid, agent, launcher, tmp_path
        for w in agent.workers.values():
            w.request_stop()
        launcher.stop_all()


def link_account(sid, password="pw-secret!", tid=500):
    def go(s):
        u = make_user(s, tid)
        subs.activate(s, u, 30, 111)
        from app.database.models import Broker
        from app.database.models import PendingConnection
        pending, term = accounts.begin_link(s, u, "MT5", "exness")
        assert term is not None
        acct = accounts.submit_credentials(s, u, pending.id, "12345678", "Exness-Trial", password)
        add_instrument(s, acct, "EURUSD")
        from app.database.models import UserStrategyConfig
        s.add(UserStrategyConfig(account_id=acct.id, broker_symbol="EURUSD", strategy_id="momentum_scalping", timeframe="M5"))
        acct.trading_status = "ACTIVE"
        from app.database.models import RiskConfig
        r = s.scalar(select(RiskConfig).where(RiskConfig.account_id == acct.id))
        r.size_mode, r.fixed_lot, r.max_total_lots = "FIXED", 0.05, 5.0
        return acct.id, acct.terminal_id
    return run_sync(go)


def wait_for(cond, agent, timeout=25.0):
    end = time.time() + timeout
    while time.time() < end:
        agent.cycle()
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_bridge_roundtrip_and_timeout_cleans_up(tmp_path):
    ea = FakeEA(tmp_path, "1", "x")
    ea.start()
    b = Bridge(tmp_path)
    assert b.request("PING", timeout=2)["login"] == "1"
    ea.mute = True
    with pytest.raises(BridgeTimeout):
        b.request("OPEN", {"symbol": "EURUSD"}, timeout=0.3)
    assert list(b.inbox.glob("*.cmd")) == []          # stale request removed so it can never execute later
    ea.stop()


def test_full_lifecycle_connect_trade_reconcile_disconnect(env):
    tc, sid, agent, launcher, tmp = env
    acct_id, term_id = link_account(sid)
    acct_active = lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE"

    # ---- connect: agent fetches credentials, starts terminal, EA authenticates, backend marks ACTIVE
    assert wait_for(acct_active, agent), "account never became ACTIVE"
    assert launcher.launched and "/portable" in launcher.launched[0]
    cfg_file = tmp / "terminals" / term_id / "startup.ini"
    assert not cfg_file.exists(), "startup config with the password must be deleted after login"
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).is_demo, write=False) is True
    # symbols and subscriptions flow
    assert wait_for(lambda: run_sync(lambda s: s.query(__import__("app.database.models", fromlist=["x"]).AccountInstrument).count(), write=False) > 0, agent)

    # ---- feed market data through the simulated EA, strategy produces orders, agent executes them
    ea = launcher.eas[term_id]
    df, htf = sc.momentum_up()
    ea.rates = {"EURUSD|M5": df.values.tolist(), "EURUSD|M15": htf.values.tolist()}
    ea.price = float(df["close"].iloc[-1])
    assert wait_for(lambda: cache.get_bars(acct_id, "EURUSD", "M15", 60) is not None and cache.get_tick(acct_id, "EURUSD", 60), agent)
    snaps = run_sync(scheduler.build_snapshots, write=False)
    plans = scheduler.evaluate_all(snaps, cache)
    assert len(plans) == 3
    run_sync(scheduler.apply_plans, plans)
    executed = lambda: run_sync(lambda s: s.query(TradeCommand).filter_by(status="EXECUTED").count(), write=False) == 3
    assert wait_for(executed, agent)
    assert ea.orders_sent == 3 and len(ea.positions) == 3
    assert all(p["sl"] > 0 for p in ea.positions.values())

    # ---- positions reconciled from the broker; trade executions recorded with ticket/price/volume
    assert wait_for(lambda: run_sync(lambda s: s.query(OpenPosition).count(), write=False) == 3, agent)
    rows = run_sync(lambda s: s.query(OpenPosition).all(), write=False)
    assert {r.strategy_id for r in rows} == {"momentum_scalping"} and all(r.sl for r in rows)
    execs = run_sync(lambda s: s.query(__import__("app.database.models", fromlist=["x"]).TradeExecution).all(), write=False)
    assert len(execs) == 3 and all(e.ticket and e.price and e.volume == 0.05 for e in execs)

    # ---- same signal again (and forced redelivery) never creates more broker orders
    run_sync(scheduler.apply_plans, scheduler.evaluate_all(run_sync(scheduler.build_snapshots, write=False), cache))
    def redeliver(s):
        for c in s.query(TradeCommand):
            c.status, c.dispatched_at = "QUEUED", None
    run_sync(redeliver)
    for _ in range(5):
        agent.cycle()
        time.sleep(0.05)
    assert ea.orders_sent == 3 and len(ea.positions) == 3

    # ---- user closes one position through the bot path; broker history reconciles
    ticket = next(iter(ea.positions))
    from app.execution import service as execution
    run_sync(lambda s: execution.queue_close(s, s.get(TradingAccount, acct_id), ticket, f"u:{ticket}", source="USER"))
    assert wait_for(lambda: ticket not in ea.positions, agent)
    assert wait_for(lambda: run_sync(lambda s: s.query(TradeHistory).filter_by(ticket=ticket).count(), write=False) == 1, agent)
    assert wait_for(lambda: run_sync(lambda s: s.query(OpenPosition).count(), write=False) == 2, agent)

    # ---- disconnect: credentials revoked, terminal stopped and folder wiped, slot released
    run_sync(lambda s: accounts.disconnect_account(s, s.get(TradingAccount, acct_id)))
    released = lambda: run_sync(lambda s: s.get(TerminalInstance, term_id).status, write=False) == "RELEASED"
    assert wait_for(released, agent)
    assert not (tmp / "terminals" / term_id).exists()
    assert run_sync(lambda s: s.scalar(select(EncryptedCredential.ciphertext)), write=False) == ""


def test_wrong_credentials_report_auth_failed_and_wipe(env):
    tc, sid, agent, launcher, tmp = env
    launcher.accept_password = "the-right-one"
    worker_mod.START_TIMEOUT_NO_LOGIN = 0.4
    acct_id, term_id = link_account(sid, password="the-wrong-one")
    assert wait_for(lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "REVOKED", agent)
    assert wait_for(lambda: run_sync(lambda s: s.get(TerminalInstance, term_id).status, write=False) == "RELEASED", agent)
    assert not (tmp / "terminals" / term_id / "startup.ini").exists()
    assert run_sync(lambda s: s.scalar(select(EncryptedCredential.ciphertext)), write=False) == ""
    worker_mod.START_TIMEOUT_NO_LOGIN = 90


def test_worker_rejects_commands_for_other_accounts_and_expired_commands(env):
    tc, sid, agent, launcher, tmp = env
    acct_id, term_id = link_account(sid)
    assert wait_for(lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE", agent)
    w = agent.workers[term_id]
    now = datetime.now(timezone.utc)
    base = {"kind": "OPEN", "terminal_id": term_id, "account_id": acct_id, "symbol": "EURUSD", "direction": "BUY", "volume": 0.05, "sl": 1.09,
            "tp": 0, "magic": 1, "comment": "c", "expires_at": (now + timedelta(seconds=60)).replace(tzinfo=None).isoformat()}
    assert w._execute({**base, "command_id": "a1", "account_id": "someone-else"})["error"] == "isolation check failed"
    assert w._execute({**base, "command_id": "a2", "terminal_id": "other-terminal"})["error"] == "isolation check failed"
    assert "expired" in w._execute({**base, "command_id": "a3", "expires_at": (now - timedelta(seconds=5)).replace(tzinfo=None).isoformat()})["error"]
    assert launcher.eas[term_id].orders_sent == 0


def test_ea_hang_yields_no_result_instead_of_a_false_failure(env, monkeypatch):
    tc, sid, agent, launcher, tmp = env
    acct_id, term_id = link_account(sid)
    assert wait_for(lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE", agent)
    w = agent.workers[term_id]
    launcher.eas[term_id].mute = True
    monkeypatch.setattr(w.bridge.__class__, "request", lambda self, op, params=None, timeout=10, req_id=None: (_ for _ in ()).throw(BridgeTimeout("x")))
    cmd = {"command_id": "t1", "kind": "OPEN", "terminal_id": term_id, "account_id": acct_id, "symbol": "EURUSD", "direction": "BUY", "volume": 0.05,
           "sl": 1.09, "tp": 0, "magic": 1, "comment": "c", "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=60)).replace(tzinfo=None).isoformat()}
    assert w._execute(cmd) is None            # outcome unknown -> backend will LOOKUP rather than assume failure


def test_agent_survives_backend_outage(env):
    tc, sid, agent, launcher, tmp = env
    class Down:
        def post(self, *a, **k):
            raise ConnectionError("render restarting")
    good = agent.client
    agent.client = Down()
    agent._stop.set()
    agent.run_forever()                        # returns cleanly after a stop; sync errors are caught, not fatal
    agent.client = good
    agent._stop.clear()
    agent.cycle()                              # recovers on the next successful sync


def test_reserved_slot_survives_real_agent_cycles_then_links(env):
    """Regression (real agent code): the agent used to be told to stop_wipe a reserved slot and the backend then released it."""
    tc, sid, agent, launcher, tmp = env
    def reserve(s):
        u = make_user(s, 901)
        subs.activate(s, u, 30, 111)
        p, t = accounts.begin_link(s, u, "MT5", "exness")
        return u.id, p.id, t.id
    uid, pid, tid = run_sync(reserve)
    for _ in range(8):
        resp = agent.cycle()
        assert all(a["terminal_id"] != tid for a in resp["terminals"])
        time.sleep(0.02)
    assert run_sync(lambda s: s.get(TerminalInstance, tid).status, write=False) == "RESERVED"
    def submit(s):
        user = s.get(__import__("app.database.models", fromlist=["x"]).User, uid)
        return accounts.submit_credentials(s, user, pid, "12345678", "Exness-Trial", "pw-secret!").id
    acct_id = run_sync(submit)
    assert wait_for(lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE", agent)
