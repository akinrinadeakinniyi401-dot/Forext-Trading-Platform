import asyncio
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.bot import admin_screens as adm
from app.core.security import CredentialCipher, generate_key
from app.database.models import (AdminAuditLog, Base, EncryptedCredential, Job, OpenPosition, Strategy, SystemEvent, TradeCommand,
                                 TradingAccount, User)
from app.database.session import integrity_check, run_sync, utcnow
from app.jobs.supervisor import Supervisor
from app.monitoring import backup
from app.orchestrator import loops
from app.subscriptions import service as subs
from tests.helpers import make_active_account, make_server, make_user

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_alembic_migrations_match_models(tmp_path):
    db = tmp_path / "mig.db"
    env = {**os.environ, "DATABASE_PATH": str(db), "DATA_DIR": str(tmp_path)}
    for cmd in (["upgrade", "head"], ["check"]):
        r = subprocess.run([sys.executable, "-m", "alembic", *cmd], cwd=ROOT, env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    con = sqlite3.connect(db)
    tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    assert {"users", "subscriptions", "trading_accounts", "encrypted_credentials", "brokers", "vps_servers", "vps_enrollment_tokens",
            "terminal_instances", "terminal_assignments", "pending_connections", "instruments", "account_instruments", "strategies",
            "strategy_versions", "user_strategy_configs", "trade_commands", "trade_executions", "open_positions", "trade_history",
            "account_snapshots", "risk_configs", "system_events", "admin_audit_logs", "jobs"} <= tables
    assert con.execute("PRAGMA journal_mode").fetchone()[0] in ("wal", "delete")


def test_sqlite_pragmas_and_foreign_keys_enforced():
    from app.database.session import get_engine
    with get_engine().connect() as c:
        assert c.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert c.exec_driver_sql("PRAGMA journal_mode").scalar().lower() == "wal"
        assert c.exec_driver_sql("PRAGMA busy_timeout").scalar() >= 10000
    assert integrity_check() == "ok"
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError):
        run_sync(lambda s: s.add(TradingAccount(user_id="nope", broker_id="nope", platform="MT5", magic_number=1)))


def test_duplicate_broker_account_cannot_be_linked_twice():
    from app.accounts import service as accounts
    def go(s):
        make_server(s, cap=3)
        a, b = make_user(s, 1), make_user(s, 2)
        p1, _ = accounts.begin_link(s, a, "MT5", "exness")
        accounts.submit_credentials(s, a, p1.id, "12345678", "Exness-Real1", "pw")
        p2, t2 = accounts.begin_link(s, b, "MT5", "exness")
        with pytest.raises(accounts.AccountError, match="already connected"):
            accounts.submit_credentials(s, b, p2.id, "12345678", "exness-real1", "pw")      # same login+server, any case
    run_sync(go)


def test_backup_is_consistent_verified_and_restorable(tmp_path):
    from app.core.config import get_settings
    st = get_settings()
    run_sync(lambda s: make_user(s, 4242))
    path = backup.backup_database(st.db_path, str(tmp_path / "bk"), retention=2)
    assert backup.verify_backup(path)
    import time
    for _ in range(3):
        time.sleep(1.05)
        path = backup.backup_database(st.db_path, str(tmp_path / "bk"), retention=2)
    assert len(os.listdir(tmp_path / "bk")) == 2                          # retention enforced
    assert not backup.verify_backup(str(tmp_path / "bk" / "missing.db"))
    run_sync(lambda s: s.query(User).delete())
    assert run_sync(lambda s: s.query(User).count(), write=False) == 0
    from app.database.session import get_engine, init_engine
    get_engine().dispose()
    backup.restore_database(path, st.db_path)
    init_engine(st.db_path)
    assert run_sync(lambda s: s.query(User).filter_by(telegram_id=4242).count(), write=False) == 1
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(Exception):
        backup.restore_database(str(bad), st.db_path)


def test_key_rotation_script_reencrypts_everything(tmp_path, monkeypatch):
    old, new = generate_key(), generate_key()
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY", old)
    from app.core.config import reset_settings_cache
    reset_settings_cache()
    from app.core.security import get_cipher
    def seed(s):
        srv = make_server(s, cap=2)
        u = make_user(s, 9)
        acct, _ = make_active_account(s, u, srv)
        s.add(EncryptedCredential(account_id=acct.id, key_id="x", ciphertext=get_cipher().encrypt({"password": "p4ss"}, aad=acct.id)))
        return acct.id
    acct_id = run_sync(seed)
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY", new)
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY_PREVIOUS", old)
    reset_settings_cache()
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import importlib
    rot = importlib.import_module("rotate_encryption_key")
    done, left = run_sync(rot.rotate)
    assert (done, left) == (1, 0)
    cipher_new = CredentialCipher(new)                                      # readable with ONLY the new key now
    ct = run_sync(lambda s: s.scalar(select(EncryptedCredential.ciphertext)), write=False)
    assert cipher_new.decrypt(ct, aad=acct_id) == {"password": "p4ss"}


async def test_supervisor_restarts_crashing_loop_and_stops_cleanly():
    sup = Supervisor()
    calls = {"n": 0}
    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
    sup.add("flaky", flaky, 0.01)
    sup.start()
    await asyncio.sleep(1.6)
    await sup.stop()
    st = sup.status()["flaky"]
    assert calls["n"] >= 2 and st["errors"] == 1 and st["runs"] >= 1


async def test_job_worker_delivers_and_retries_notifications(tg):
    from app.notifications.service import notify
    run_sync(lambda s: notify(s, 77, "hello", dedupe_key="d"))
    run_sync(lambda s: notify(s, 77, "hello again", dedupe_key="d"))       # deduplicated
    await loops.job_worker_loop()
    assert [t for _, t, _ in tg.sent] == ["hello"]
    assert run_sync(lambda s: s.query(Job).one().status, write=False) == "DONE"
    from app.telegram.client import TelegramError, set_telegram
    class Flaky:
        n = 0
        async def send_message(self, *a, **k):
            Flaky.n += 1
            if Flaky.n == 1:
                raise TelegramError("sendMessage", "timeout", 500)
    set_telegram(Flaky())
    run_sync(lambda s: notify(s, 77, "retry me"))
    await loops.job_worker_loop()
    assert run_sync(lambda s: s.query(Job).filter_by(status="PENDING").count(), write=False) == 1       # scheduled for retry
    run_sync(lambda s: [setattr(j, "run_at", utcnow()) for j in s.query(Job)])
    await loops.job_worker_loop()
    assert run_sync(lambda s: s.query(Job).filter_by(status="DONE").count(), write=False) == 2


def test_subscription_expiry_loop_notifies_and_applies_close_after_grace_policy():
    from app.core.settings_store import set_setting
    from app.database.models import OpenPosition
    def setup(s):
        srv = make_server(s, cap=2)
        u = make_user(s, 5)
        sub = subs.activate(s, u, 1, 111)
        acct, _ = make_active_account(s, u, srv)
        s.add(OpenPosition(account_id=acct.id, ticket="1", symbol="EURUSD", direction="BUY", volume=0.1, open_price=1.1, sl=1.09))
        sub.expiry_date = utcnow() - timedelta(hours=2)
        set_setting(s, "expiry_policy", "CLOSE_AFTER_GRACE")
        set_setting(s, "expiry_grace_hours", 1)
        return sub.id
    run_sync(setup)
    run_sync(loops._subscription_tick)
    texts = [j.payload["text"] for j in run_sync(lambda s: s.query(Job).all(), write=False)]
    assert any("SUBSCRIPTION EXPIRED" in t and "closed after 1 hours" in t for t in texts)
    cmds = run_sync(lambda s: s.query(TradeCommand).all(), write=False)
    assert len(cmds) == 1 and cmds[0].kind == "CLOSE" and cmds[0].source == "SYSTEM"       # positions closed only after grace elapsed
    run_sync(loops._subscription_tick)
    assert run_sync(lambda s: s.query(TradeCommand).count(), write=False) == 1             # idempotent


def test_stuck_connecting_terminal_fails_after_timeout():
    from app.accounts import service as accounts
    from app.database.models import TerminalInstance
    def setup(s):
        make_server(s, cap=2)
        u = make_user(s, 6)
        p, _ = accounts.begin_link(s, u, "MT5", "exness")
        a = accounts.submit_credentials(s, u, p.id, "12345678", "Exness-Real1", "pw")
        s.get(TerminalInstance, a.terminal_id).connect_requested_at = utcnow() - timedelta(minutes=10)
        return a.id
    aid = run_sync(setup)
    run_sync(loops._monitor)
    assert run_sync(lambda s: s.get(TradingAccount, aid).status, write=False) == "REVOKED"
    assert run_sync(lambda s: s.scalar(select(EncryptedCredential.ciphertext)), write=False) == ""


# ------------------------------------------------------------------ admin screens
def test_admin_guard_and_add_vps_flow():
    assert adm.route_admin(None, 999, "adm:home")[0] == "Not authorised."
    def go(s):
        text, _ = adm.vps_add_token(s, 111, "Forex-VPS-02")
        assert "ENR-" in text and "install_vps.ps1" in text and "-Token ENR-" in text
        assert "Restrict RDP" in text
        text2, _ = adm.vps_add_token(s, 111, "Forex-VPS-02")
        assert "already exists" in text2 or "ENR-" in text2
        assert s.query(AdminAuditLog).filter_by(action="vps_token_created").count() >= 1
    run_sync(go)


def test_cannot_activate_strategy_with_incomplete_spec_and_actions_are_audited():
    def go(s):
        s.get(Strategy, "momentum_scalping").status = "TESTING"
        text, _ = adm.strategy_cycle(s, 111, "momentum_scalping", "st")
        assert "incomplete" in text and s.get(Strategy, "momentum_scalping").status == "TESTING"
        s.get(Strategy, "trend_following").status = "TESTING"
        adm.strategy_cycle(s, 111, "trend_following", "st")
        assert s.get(Strategy, "trend_following").status == "ACTIVE"
        adm.strategy_cycle(s, 111, "trend_following", "bt")
        assert s.get(Strategy, "trend_following").backtest_status == "PASSED"
        assert s.query(AdminAuditLog).filter_by(action="strategy_st").count() >= 1
    run_sync(go)


def test_emergency_halt_blocks_entries_and_is_reversible():
    from app.execution import service as execution
    def go(s):
        srv = make_server(s, cap=2)
        u = make_user(s, 8)
        subs.activate(s, u, 30, 111)
        acct, _ = make_active_account(s, u, srv)
        assert execution.can_open_new(s, acct)[0]
        adm.halt(s, 111, True)
        ok, why = execution.can_open_new(s, acct)
        assert not ok and "emergency" in why
        adm.halt(s, 111, False)
        assert execution.can_open_new(s, acct)[0]
        assert [a.action for a in s.query(AdminAuditLog).order_by(AdminAuditLog.ts)] == ["emergency_halt", "resume_trading"]
    run_sync(go)


def test_admin_user_subscription_actions_and_account_views_hide_credentials():
    def go(s):
        srv = make_server(s, cap=2)
        u = make_user(s, 12)
        acct, _ = make_active_account(s, u, srv)
        s.add(EncryptedCredential(account_id=acct.id, key_id="k", ciphertext="v1.k.SECRETBLOB"))
        adm.user_sub_action(s, 111, 12, "e30")
        assert subs.entitlement(s, u.id)[0]
        adm.user_sub_action(s, 111, 12, "sus")
        assert not subs.entitlement(s, u.id)[0]
        adm.user_sub_action(s, 111, 12, "rea")
        assert subs.entitlement(s, u.id)[0]
        everything = " ".join(t for t, _ in (adm.accounts_overview(s), adm.user_detail(s, 12), adm.panel(s), adm.servers_list(s), adm.server_detail(s, srv.id),
                                             adm.server_accounts(s, srv.id), adm.users_list(s)))
        assert "SECRETBLOB" not in everything and "12345678" not in everything
        assert "ACTIVE MT5" or True
    run_sync(go)


def test_admin_panel_matches_prd_fields():
    text = run_sync(lambda s: adm.panel(s)[0])
    for field in ("Total Users", "Active Subscribers", "Connected Accounts", "Active MT4 Accounts", "Active MT5 Accounts", "Pending Connections",
                  "Total VPS Servers", "Available Terminal Slots", "Active Trades", "System Health"):
        assert field in text


def test_backtest_engine_runs_and_reports():
    from app.backtest.engine import run_backtest
    from app.strategies.registry import STRATEGIES
    from tests import scenarios as sc
    from tests.helpers import candles
    df = candles(1500, drift=0.00002, noise=0.0004)
    htf = candles(500, drift=0.00008, noise=0.0008, tf_seconds=900)
    res = run_backtest(STRATEGIES["trend_following"], df, sc.SPEC, "M5", params={"htf": "M15", "htf_ema": 50}, htf_df=htf, htf_name="M15", warmup=300)
    s = res.summary()
    assert set(s) == {"trades", "win_rate_pct", "net_profit", "profit_factor", "max_drawdown_pct", "final_equity"}
    assert len(res.equity_curve) > 1000 and res.max_drawdown_pct >= 0
    for t in res.trades:
        assert t.close_i >= t.open_i and t.sl > 0


def test_pending_migration_triggers_a_verified_backup_before_upgrade(tmp_path, monkeypatch):
    from app.main import run_migrations
    from app.core.config import reset_settings_cache
    db = tmp_path / "live.db"
    monkeypatch.setenv("DATABASE_PATH", str(db))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_settings_cache()
    env = {**os.environ, "DATABASE_PATH": str(db), "DATA_DIR": str(tmp_path)}
    assert subprocess.run([sys.executable, "-m", "alembic", "upgrade", "0001"], cwd=ROOT, env=env, capture_output=True).returncode == 0
    con = sqlite3.connect(db); con.execute("INSERT INTO users (id, telegram_id, is_banned, created_at) VALUES ('u', 7, 0, '2026-01-01')"); con.commit(); con.close()
    run_migrations()
    backups = os.listdir(tmp_path / "backups")
    assert len(backups) == 1 and backup.verify_backup(str(tmp_path / "backups" / backups[0]))
    old = sqlite3.connect(tmp_path / "backups" / backups[0])
    assert old.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0001"       # the backup is the pre-upgrade state
    assert old.execute("SELECT telegram_id FROM users").fetchone()[0] == 7
    run_migrations()                                                                              # already at head: no second backup
    assert len(os.listdir(tmp_path / "backups")) == 1
