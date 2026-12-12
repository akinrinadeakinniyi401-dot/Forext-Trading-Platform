"""Regression + behaviour tests for account linking: reservations, expiry, retries, cancellation, capacity recovery."""
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.accounts import service as accounts
from app.bot import admin_screens as adm
from app.database.models import (EncryptedCredential, Job, PendingConnection, TerminalInstance, TradingAccount, User, VpsServer)
from app.database.session import run_sync, utcnow
from app.monitoring.agent_sync import process_sync, _auth_failed
from app.orchestrator import loops
from app.vps_manager import service as vps
from tests.helpers import make_active_account, make_server, make_user
from tests.integration.test_bot_flow import USER, OTHER, ADMIN, all_text, drain, link_account, press, say

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def link(s, user, platform="MT5", code="exness"):
    return accounts.begin_link(s, user, platform, code)


def terminals(s=None):
    return run_sync(lambda s: s.query(TerminalInstance).all(), write=False)


def usage(server_id):
    return run_sync(lambda s: vps.server_usage(s, s.get(VpsServer, server_id)), write=False)


def sync(server_id, report):
    return run_sync(lambda s: process_sync(s, s.get(VpsServer, server_id), report))


def texts(chat):
    return [j.payload["text"] for j in run_sync(lambda s: s.query(Job).all(), write=False) if j.payload.get("chat_id") == chat]


# ------------------------------------------------------------------ the original bug
def test_reserved_slot_is_never_stopped_or_released_by_agent_sync():
    """Regression: a RESERVED terminal had desired_state STOPPED, the sync told the agent to stop_wipe it, the agent reported
    STOPPED and the backend released the reservation seconds after creating it."""
    srv = run_sync(lambda s: make_server(s, cap=1).id)
    pid, tid = run_sync(lambda s: (lambda r: (r[0].id, r[1].id))(link(s, make_user(s, 1))))
    for _ in range(5):
        resp = sync(srv, {"terminals": []})
        assert resp["terminals"] == []                               # no stop_wipe / run action for a reservation
    sync(srv, {"terminals": [{"terminal_id": tid, "status": "STOPPED"}]})      # even a (stale) STOPPED report is ignored
    t, p = run_sync(lambda s: (s.get(TerminalInstance, tid).status, s.get(PendingConnection, pid).status), write=False)
    assert (t, p) == ("RESERVED", "SLOT_RESERVED")
    assert usage(srv)["pending"] == 1 and usage(srv)["available"] == 0


async def test_successful_linking_survives_agent_syncs_between_every_step(tg):
    srv = run_sync(lambda s: make_server(s, cap=1).id)
    await say(USER, "/start")
    await press(USER, "tos:yes")
    await press(USER, "lnk:brk:MT5:exness")
    sync(srv, {"terminals": []})
    await say(USER, "12345678")
    sync(srv, {"terminals": []})
    await say(USER, "Exness-MT5Trial9")
    sync(srv, {"terminals": []})
    await say(USER, "S3cretPass!")
    text = all_text(tg, USER)
    assert "Credentials received" in text and "expired" not in text and "no longer" not in text
    acct = run_sync(lambda s: s.scalar(select(TradingAccount)), write=False)
    assert acct.status == "CONNECTING"
    resp = sync(srv, {"terminals": []})
    assert resp["terminals"][0]["action"] == "run"                     # now (and only now) the agent is told to run it
    assert usage(srv) == {"active": 0, "pending": 1, "stopping": 0, "used": 1, "available": 0}


# ------------------------------------------------------------------ expiry
async def test_expired_reservation_is_released_pending_closed_user_told_and_capacity_recovers(tg):
    srv = run_sync(lambda s: make_server(s, cap=1).id)
    await say(USER, "/start")
    await press(USER, "tos:yes")
    await press(USER, "lnk:brk:MT5:exness")
    assert usage(srv)["available"] == 0
    run_sync(lambda s: setattr(s.scalar(select(TerminalInstance)), "reserved_until", utcnow() - timedelta(minutes=1)))
    run_sync(loops._monitor)                                           # the scheduled cleanup
    t, p = run_sync(lambda s: (s.scalar(select(TerminalInstance)).status, s.scalar(select(PendingConnection)).status), write=False)
    assert (t, p) == ("RELEASED", "EXPIRED")
    assert usage(srv)["available"] == 1                                # capacity recovered
    await drain()
    assert "expired" in all_text(tg, USER)
    # the user keeps typing into the old conversation: no password is requested or kept
    tg.sent.clear(); tg.edits.clear()
    mid = await say(USER, "12345678")
    assert (USER, mid) in tg.deleted                                   # message still deleted immediately
    assert "expired" in all_text(tg, USER) and "Step 2" not in all_text(tg, USER)
    state = run_sync(lambda s: __import__("app.bot.ui", fromlist=["x"]).get_state(s, USER), write=False)
    assert state[0] is None
    assert run_sync(lambda s: s.query(TradingAccount).count(), write=False) == 0
    assert run_sync(lambda s: s.query(EncryptedCredential).count(), write=False) == 0


async def test_retry_after_expiry_creates_exactly_one_new_open_request_and_reservation(tg):
    srv = run_sync(lambda s: make_server(s, cap=1).id)
    await say(USER, "/start")
    await press(USER, "tos:yes")
    await press(USER, "lnk:brk:MT5:exness")
    run_sync(lambda s: setattr(s.scalar(select(TerminalInstance)), "reserved_until", utcnow() - timedelta(minutes=1)))
    run_sync(loops._monitor)
    await press(USER, "lnk:brk:MT5:exness")
    await press(USER, "lnk:brk:MT5:exness")                            # impatient double tap
    def check(s):
        open_p = s.query(PendingConnection).filter(PendingConnection.status.in_(("WAITING_FOR_SERVER", "SLOT_RESERVED"))).all()
        reserved = s.query(TerminalInstance).filter_by(status="RESERVED").all()
        assert len(open_p) == 1 and open_p[0].status == "SLOT_RESERVED" and len(reserved) == 1
        assert open_p[0].terminal_id == reserved[0].id and reserved[0].pending_id == open_p[0].id
        assert s.query(PendingConnection).filter_by(status="EXPIRED").count() == 1
    run_sync(check)
    assert usage(srv)["used"] == 1
    await say(USER, "12345678"); await say(USER, "Exness-MT5Trial9"); await say(USER, "pw-one")
    assert run_sync(lambda s: s.scalar(select(TradingAccount.status)), write=False) == "CONNECTING"


# ------------------------------------------------------------------ retries
def test_retrying_connect_reuses_the_same_request_and_slot_and_extends_it():
    def go(s):
        make_server(s, cap=2)
        u = make_user(s, 1)
        p1, t1 = link(s, u)
        t1.reserved_until = utcnow() + timedelta(minutes=1)
        p2, t2 = link(s, u)
        assert p1.id == p2.id and t1.id == t2.id
        assert t2.reserved_until > utcnow() + timedelta(minutes=5)         # sliding expiry
        assert s.query(TerminalInstance).filter_by(status="RESERVED").count() == 1
        assert s.query(PendingConnection).count() == 1
        p3, t3 = link(s, u, "MT5", "deriv")                                # a different broker is a different request
        assert p3.id != p1.id and s.query(PendingConnection).count() == 2
    run_sync(go)


def test_database_rejects_duplicate_open_requests_and_duplicate_reservations():
    def go(s):
        srv = make_server(s, cap=3)
        u = make_user(s, 1)
        p, t = link(s, u)
        from app.database.models import Broker
        b = s.scalar(select(Broker).where(Broker.code == "exness"))
        with pytest.raises(IntegrityError):
            with s.begin_nested():
                s.add(PendingConnection(user_id=u.id, platform="MT5", broker_id=b.id, status="WAITING_FOR_SERVER"))
                s.flush()
        with pytest.raises(IntegrityError):
            with s.begin_nested():
                s.add(TerminalInstance(server_id=srv.id, slot_number=9, platform="MT5", broker_id=b.id, status="RESERVED", pending_id=p.id))
                s.flush()
    run_sync(go)


def test_submit_after_slot_lost_is_repaired_when_capacity_exists_and_requeued_when_not():
    def go(s):
        srv = make_server(s, cap=1)
        u = make_user(s, 1)
        p, t = link(s, u)
        t.status = "RELEASED"                                              # terminal vanished underneath the request
        acct = accounts.submit_credentials(s, u, p.id, "12345678", "Exness-Real1", "pw")     # re-reserved transparently
        assert acct.status == "CONNECTING" and s.query(EncryptedCredential).count() == 1
        u2 = make_user(s, 2)
        p2, t2 = link(s, u2)
        assert t2 is None                                                  # capacity now full
        p2.status = "SLOT_RESERVED"                                        # corrupt: claims a slot it does not have
        with pytest.raises(accounts.AccountError, match="nothing was saved"):
            accounts.submit_credentials(s, u2, p2.id, "87654321", "Exness-Real1", "pw2")
        assert p2.status == "WAITING_FOR_SERVER" and s.query(EncryptedCredential).count() == 1
    run_sync(go)


# ------------------------------------------------------------------ cancellation
async def test_cancel_releases_slot_and_gives_it_to_the_next_waiting_user(tg):
    srv = run_sync(lambda s: make_server(s, cap=1).id)
    await say(USER, "/start"); await press(USER, "tos:yes"); await press(USER, "lnk:brk:MT5:exness")
    await say(OTHER, "/start"); await press(OTHER, "tos:yes"); await press(OTHER, "lnk:brk:MT5:exness")      # waits: full
    pend = run_sync(lambda s: {p.user_id: p for p in s.query(PendingConnection).all()}, write=False)
    mine = run_sync(lambda s: s.scalar(select(PendingConnection).join(User, User.id == PendingConnection.user_id).where(User.telegram_id == USER)), write=False)
    await press(OTHER, f"lnk:cancel:{mine.id}")                       # someone else cannot cancel my request
    assert run_sync(lambda s: s.get(PendingConnection, mine.id).status, write=False) == "SLOT_RESERVED"
    await press(USER, f"lnk:cancel:{mine.id}")
    def check(s):
        assert s.get(PendingConnection, mine.id).status == "CANCELLED"
        waiting = s.scalar(select(PendingConnection).join(User, User.id == PendingConnection.user_id).where(User.telegram_id == OTHER))
        assert waiting.status == "SLOT_RESERVED"                       # next in line got the slot
        assert s.query(TerminalInstance).filter_by(status="RELEASED").count() == 1
    run_sync(check)
    await press(USER, f"lnk:cancel:{mine.id}")                        # idempotent
    await drain()
    assert "A TRADING SLOT IS NOW AVAILABLE" in all_text(tg, OTHER)
    assert run_sync(lambda s: s.query(EncryptedCredential).count(), write=False) == 0


# ------------------------------------------------------------------ capacity recovery
def test_reconcile_repairs_inconsistencies_and_frees_capacity():
    def go(s):
        srv = make_server(s, cap=3)
        u1, u2, u3, u4 = (make_user(s, i) for i in (1, 2, 3, 4))
        # A: request says SLOT_RESERVED but its terminal was released (the original failure mode)
        pa, ta = link(s, u1)
        ta.status = "RELEASED"
        # B: orphan RESERVED terminal whose request was cancelled
        pb, tb = link(s, u2)
        pb.status = "CANCELLED"
        # C: terminal stuck CONNECTING without any account
        pc, tc = link(s, u3)
        tc.status, tc.pending_id = "CONNECTING", None
        pc.status = "COMPLETED"                                          # credentials were "submitted" but no account row exists
        # a valid active account that must never be touched
        good, good_term = make_active_account(s, u4, srv, login="55556666", magic=5000099)
        s.add(EncryptedCredential(account_id=good.id, key_id="k", ciphertext="v1.k.KEEPME"))
        s.flush()
        fixed = vps.reconcile_reservations(s)
        assert fixed["pending_repaired"] == 1 and fixed["orphan_reservations"] == 1 and fixed["stuck_connecting"] == 1
        assert pa.status == "WAITING_FOR_SERVER" and pa.terminal_id is None
        assert tb.status == "RELEASED" and tc.status == "RELEASED"
        assert good.status == "ACTIVE" and good_term.status == "ACTIVE"
        assert s.scalar(select(EncryptedCredential.ciphertext).where(EncryptedCredential.account_id == good.id)) == "v1.k.KEEPME"
        assert vps.reconcile_reservations(s) == {k: 0 for k in fixed}   # idempotent
        assert vps.process_pending(s) == 1 and pa.status == "SLOT_RESERVED"  # repaired request re-assigned automatically
        assert vps.server_usage(s, srv)["used"] == 2                         # good account + A's new slot
    run_sync(go)


def test_reconcile_frees_unconfirmed_stopping_terminals_and_expires_ancient_requests():
    def go(s):
        srv = make_server(s, cap=1)
        u = make_user(s, 1)
        acct, term = make_active_account(s, u, srv)
        accounts.disconnect_account(s, acct)
        term.last_status_at = utcnow() - timedelta(minutes=30)
        assert vps.reconcile_reservations(s)["stuck_stopping"] == 0         # still within the grace period
        term.last_status_at = utcnow() - timedelta(minutes=90)
        assert vps.reconcile_reservations(s)["stuck_stopping"] == 1 and term.status == "RELEASED"
        assert vps.server_usage(s, srv)["available"] == 1
        u2 = make_user(s, 2)
        srv.approval_status = "PAUSED"
        p, t = link(s, u2)
        assert t is None
        p.created_at = utcnow() - timedelta(days=8)
        assert vps.reconcile_reservations(s)["stale_requests"] == 1 and p.status == "EXPIRED"
    run_sync(go)


async def test_failed_authentication_does_not_keep_consuming_capacity_and_user_can_retry(tg):
    srv = run_sync(lambda s: make_server(s, cap=1).id)
    await link_account(tg, password="WrongPass1")
    term_id = run_sync(lambda s: s.scalar(select(TerminalInstance.id)), write=False)
    sync(srv, {"terminals": [{"terminal_id": term_id, "status": "AUTH_FAILED"}]})
    assert usage(srv)["available"] == 0                                    # still STOPPING until the VPS confirms the wipe
    sync(srv, {"terminals": [{"terminal_id": term_id, "status": "STOPPED"}]})
    assert usage(srv)["available"] == 1
    await drain()
    await press(USER, "lnk:brk:MT5:exness")                                # retry works immediately
    assert run_sync(lambda s: s.query(PendingConnection).filter_by(status="SLOT_RESERVED").count(), write=False) == 1
    await say(USER, "12345678"); await say(USER, "Exness-MT5Trial9"); await say(USER, "RightPass1")
    assert run_sync(lambda s: s.query(TradingAccount).filter(TradingAccount.status == "CONNECTING").count(), write=False) == 1


def test_admin_can_release_a_held_slot_and_cannot_use_it_without_being_admin():
    def go(s):
        srv = make_server(s, cap=1)
        u = make_user(s, 1)
        p, t = link(s, u)
        text, kb = adm.pending_list(s)
        assert "slot held until" in text and any("adm:relr:" in b["callback_data"] for row in kb for b in row)
        assert adm.route_admin(s, 999, f"adm:relr:{p.id}")[0] == "Not authorised."
        assert p.status == "SLOT_RESERVED"
        adm.route_admin(s, ADMIN, f"adm:relr:{p.id}")
        assert p.status == "CANCELLED" and t.status == "RELEASED" and vps.server_usage(s, srv)["available"] == 1
        assert adm.route_admin(s, ADMIN, f"adm:relr:{p.id}")[0].startswith("Request is no longer open")
    run_sync(go)


# ------------------------------------------------------------------ migration repairs data created by the old bug
def test_migration_0002_repairs_existing_database(tmp_path):
    db = tmp_path / "old.db"
    env = {**os.environ, "DATABASE_PATH": str(db), "DATA_DIR": str(tmp_path)}
    run = lambda *a: subprocess.run([sys.executable, "-m", "alembic", *a], cwd=ROOT, env=env, capture_output=True, text=True)
    assert run("upgrade", "0001").returncode == 0
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("INSERT INTO users (id, telegram_id, is_banned, created_at) VALUES ('u1', 1, 0, '2026-01-01'), ('u2', 2, 0, '2026-01-01')")
    con.execute("INSERT INTO brokers (id, code, name, platforms, enabled) VALUES ('b1', 'exness', 'Exness', '[\"MT5\"]', 1)")
    con.execute("INSERT INTO vps_servers (id, name, max_terminals, approval_status, health_status, registered_at, secret_version, full_alert_sent, offline_alert_sent, resources) "
                "VALUES ('s1', 'S', 1, 'APPROVED', 'ONLINE', '2026-01-01', 1, 0, 0, '{}')")
    # two open requests for the same user/broker (duplicates), one SLOT_RESERVED whose terminal was released, one orphan reservation
    con.execute("INSERT INTO pending_connections (id, user_id, platform, broker_id, status, terminal_id, created_at, updated_at, preferences) VALUES "
                "('p_old', 'u1', 'MT5', 'b1', 'SLOT_RESERVED', 't_dead', '2026-01-01 10:00:00', '2026-01-01', '{}'),"
                "('p_new', 'u1', 'MT5', 'b1', 'WAITING_FOR_SERVER', NULL, '2026-01-02 10:00:00', '2026-01-02', '{}')")
    con.execute("INSERT INTO terminal_instances (id, server_id, slot_number, platform, broker_id, status, pending_id, created_at, desired_state) VALUES "
                "('t_dead', 's1', 1, 'MT5', 'b1', 'RELEASED', 'p_old', '2026-01-01', 'STOPPED'),"
                "('t_orphan', 's1', 2, 'MT5', 'b1', 'RESERVED', 'p_gone', '2026-01-01', 'STOPPED')")
    con.commit(); con.close()
    r = run("upgrade", "head")
    assert r.returncode == 0, r.stderr
    con = sqlite3.connect(db)
    assert dict(con.execute("SELECT id, status FROM pending_connections")) == {"p_old": "CANCELLED", "p_new": "WAITING_FOR_SERVER"}
    assert dict(con.execute("SELECT id, status FROM terminal_instances")) == {"t_dead": "RELEASED", "t_orphan": "RELEASED"}
    assert "subscription_requests" in {x[0] for x in con.execute("select name from sqlite_master where type='table'")}
    assert run("check").returncode == 0
