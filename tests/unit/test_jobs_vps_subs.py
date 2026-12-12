from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.security import hash_enrollment_token
from app.database.models import Job, PendingConnection, TerminalInstance, VpsEnrollmentToken, VpsServer
from app.database.session import run_sync, utcnow
from app.jobs import queue
from app.subscriptions import service as subs
from app.vps_manager import service as vps
from tests.helpers import make_server, make_user


# ------------------------------------------------------------------ job queue
def test_enqueue_dedupe_claim_complete():
    def go(s):
        assert queue.enqueue(s, "k", {"a": 1}, dedupe_key="d1")
        assert queue.enqueue(s, "k", {"a": 2}, dedupe_key="d1") is None      # duplicate ignored
        job = queue.claim_next(s, "w1")
        assert job["payload"] == {"a": 1} and job["attempts"] == 1
        assert queue.claim_next(s, "w2") is None                              # already claimed
        queue.complete(s, job["id"])
        assert s.get(Job, job["id"]).status == "DONE"
    run_sync(go)


def test_failure_retries_then_dies():
    def go(s):
        queue.enqueue(s, "k", max_attempts=2)
        j = queue.claim_next(s, "w")
        queue.fail(s, j["id"], "boom", retry_in=0)
        j2 = queue.claim_next(s, "w")
        assert j2["attempts"] == 2
        queue.fail(s, j2["id"], "boom again", retry_in=0)
        assert s.get(Job, j["id"]).status == "DEAD"
    run_sync(go)


def test_stale_lock_recovered_after_crash():
    def go(s):
        queue.enqueue(s, "k")
        j = queue.claim_next(s, "w", lease_seconds=-1)          # lease already expired, as after a crash
        assert queue.claim_next(s, "w2") is None
        assert queue.recover_stale(s) == 1
        assert queue.claim_next(s, "w2")["id"] == j["id"]
    run_sync(go)


def test_delayed_job_not_claimed_early():
    run_sync(lambda s: queue.enqueue(s, "k", delay_seconds=3600))
    assert run_sync(lambda s: queue.claim_next(s, "w")) is None


# ------------------------------------------------------------------ enrollment
def test_enrollment_token_single_use_and_expiry():
    def go(s):
        token, exp = vps.create_enrollment_token(s, 111, "VPS-A")
        row = s.scalar(select(VpsEnrollmentToken))
        assert row.token_hash == hash_enrollment_token(token) and token not in row.token_hash   # only the hash is stored
        server, secret = vps.enroll_server(s, token, {"cpu_cores": 4, "ram_mb": 8192, "storage_gb": 100, "hostname": "h"})
        assert server.approval_status == "PENDING_APPROVAL" and server.max_terminals == 0 and secret
        with pytest.raises(vps.EnrollmentError):
            vps.enroll_server(s, token, {})                       # second use fails
        t2, _ = vps.create_enrollment_token(s, 111, "VPS-B")
        s.scalar(select(VpsEnrollmentToken).where(VpsEnrollmentToken.server_name == "VPS-B")).expires_at = utcnow() - timedelta(seconds=1)
        with pytest.raises(vps.EnrollmentError):
            vps.enroll_server(s, t2, {})                          # expired token fails
        with pytest.raises(vps.EnrollmentError):
            vps.enroll_server(s, "ENR-bogus", {})
    run_sync(go)


def test_duplicate_server_name_rejected():
    def go(s):
        vps.create_enrollment_token(s, 111, "Same")
        t, _ = vps.create_enrollment_token(s, 111, "Other")
        vps.enroll_server(s, t, {})
        with pytest.raises(vps.EnrollmentError):
            vps.create_enrollment_token(s, 111, "Other")
    run_sync(go)


def test_approve_requires_capacity():
    def go(s):
        t, _ = vps.create_enrollment_token(s, 111, "V")
        srv, _ = vps.enroll_server(s, t, {"cpu_cores": 2, "ram_mb": 4096})
        ok, msg = vps.approve_server(s, srv, 111)
        assert not ok and "capacity" in msg.lower()
        vps.set_capacity(s, srv, 2, 111)
        assert vps.approve_server(s, srv, 111)[0] and srv.approval_status == "APPROVED"
    run_sync(go)


# ------------------------------------------------------------------ allocation / capacity / pending
def _pending(s, user, platform="MT5", code="exness"):
    from app.accounts.service import begin_link
    return begin_link(s, user, platform, code)


def test_allocation_fills_capacity_then_goes_pending_and_alerts_admin():
    def go(s):
        srv = make_server(s, cap=2)
        u1, u2, u3 = make_user(s, 1), make_user(s, 2), make_user(s, 3)
        p1, t1 = _pending(s, u1)
        p2, t2 = _pending(s, u2)
        assert t1 and t2 and t1.server_id == srv.id and {t1.slot_number, t2.slot_number} == {1, 2}
        p3, t3 = _pending(s, u3)
        assert t3 is None and p3.status == "WAITING_FOR_SERVER" and p3.terminal_id is None
        usage = vps.server_usage(s, srv)
        assert usage == {"active": 0, "pending": 2, "stopping": 0, "used": 2, "available": 0}
        assert vps.capacity_label(srv, usage) == "FULL" and srv.full_alert_sent
        texts = [j.payload["text"] for j in s.scalars(select(Job).where(Job.kind == "send_message"))]
        assert any("VPS CAPACITY ALERT" in t and "Available slots: 0" in t and "Purchase and register another Windows VPS" in t for t in texts)
        assert any("waiting for a server" in t for t in texts)               # second alert once a user is actually waiting
    run_sync(go)


def test_no_passwords_requested_without_slot_and_pending_has_no_credentials():
    from app.accounts import service as accounts
    def go(s):
        u = make_user(s, 5)
        p, t = _pending(s, u)
        assert t is None
        with pytest.raises(accounts.AccountError):
            accounts.submit_credentials(s, u, p.id, "12345678", "Exness-Real1", "pw")
        assert PendingConnection.__table__.c.keys() and "password" not in " ".join(PendingConnection.__table__.c.keys())
    run_sync(go)


def test_capacity_freed_assigns_waiting_user_fifo_and_notifies():
    def go(s):
        srv = make_server(s, cap=1)
        a, b, c = make_user(s, 1), make_user(s, 2), make_user(s, 3)
        pa, ta = _pending(s, a)
        pb, tb = _pending(s, b)
        pc, tc = _pending(s, c)
        assert tb is None and tc is None
        pa.status = "CANCELLED"                                 # user A leaves the queue; their slot is freed
        vps.release_terminal(s, ta, "test", pending_outcome=None)
        assert vps.process_pending(s) == 1
        assert pb.status == "SLOT_RESERVED" and pc.status == "WAITING_FOR_SERVER"      # FIFO
        msgs = [j.payload for j in s.scalars(select(Job)) if j.payload.get("chat_id") == 2]
        assert any("SLOT" in m["text"] for m in msgs)
    run_sync(go)


def test_new_server_approval_triggers_pending_assignment():
    def go(s):
        u = make_user(s, 9)
        p, t = _pending(s, u)
        assert t is None
        t_, _ = vps.create_enrollment_token(s, 111, "NewBox")
        srv, _ = vps.enroll_server(s, t_, {"cpu_cores": 4, "ram_mb": 8192})
        vps.set_capacity(s, srv, 3, 111)
        vps.approve_server(s, srv, 111)
        assert p.status == "SLOT_RESERVED"
    run_sync(go)


def test_offline_paused_and_unsupported_servers_are_not_used():
    def go(s):
        make_server(s, "off", cap=5, online=False)
        make_server(s, "paused", cap=5)
        s.scalar(select(VpsServer).where(VpsServer.name == "paused")).approval_status = "PAUSED"
        make_server(s, "mt4only", cap=5, templates=["MT4"])
        u = make_user(s, 7)
        p, t = _pending(s, u, "MT5", "exness")
        assert t is None
    run_sync(go)


def test_reservation_expiry_releases_slot():
    def go(s):
        make_server(s, cap=1)
        u = make_user(s, 1)
        p, t = _pending(s, u)
        t.reserved_until = utcnow() - timedelta(minutes=1)
        assert vps.expire_reservations(s) == 1
        assert t.status == "RELEASED" and p.status == "EXPIRED"
        assert vps.total_available_slots(s) == 1
    run_sync(go)


def test_cancel_pending_releases_reserved_slot():
    from app.accounts.service import cancel_pending
    def go(s):
        make_server(s, cap=1)
        u = make_user(s, 1)
        p, t = _pending(s, u)
        assert cancel_pending(s, u, p.id) and t.status == "RELEASED"
        other = make_user(s, 2)
        assert not cancel_pending(s, other, p.id)               # cannot cancel someone else's request
    run_sync(go)


def test_load_balancing_prefers_less_loaded_server():
    def go(s):
        a = make_server(s, "a", cap=4)
        b = make_server(s, "b", cap=4)
        _, t1 = _pending(s, make_user(s, 1))
        _, t2 = _pending(s, make_user(s, 2))
        assert {t1.server_id, t2.server_id} == {a.id, b.id}
    run_sync(go)


def test_server_offline_marks_terminals_unavailable_and_alerts():
    from tests.helpers import make_active_account
    def go(s):
        srv = make_server(s, cap=2)
        u = make_user(s, 1)
        acct, term = make_active_account(s, u, srv)
        srv.last_heartbeat = utcnow() - timedelta(minutes=10)
        vps.monitor_servers(s)
        assert srv.health_status == "OFFLINE" and term.status == "UNAVAILABLE" and acct.status == "UNAVAILABLE"
        texts = [j.payload["text"] for j in s.scalars(select(Job))]
        assert any("VPS OFFLINE" in t for t in texts) and any("TEMPORARILY UNAVAILABLE" in t for t in texts)
        vps.monitor_servers(s)                                   # no duplicate admin alert
        assert sum("VPS OFFLINE" in j.payload["text"] for j in s.scalars(select(Job))) == 1
    run_sync(go)


# ------------------------------------------------------------------ subscriptions
def test_subscription_lifecycle():
    def go(s):
        u = make_user(s, 1)
        assert subs.entitlement(s, u.id)[0] is False
        sub = subs.activate(s, u, 30, 111)
        assert subs.entitlement(s, u.id)[0]
        old = sub.expiry_date
        subs.extend(s, u, 10, 111)
        assert sub.expiry_date == old + timedelta(days=10)
        assert subs.suspend(s, u, 111) and not subs.entitlement(s, u.id)[0]
        assert subs.reactivate(s, u, 111) and subs.entitlement(s, u.id)[0]
        sub.expiry_date = utcnow() - timedelta(seconds=1)
        assert not subs.entitlement(s, u.id)[0]
        assert [x.id for x in subs.expire_due(s)] == [sub.id] and sub.status == "EXPIRED"
        subs.extend(s, u, 5, 111)                                # renewing an expired sub reactivates it from now
        assert subs.entitlement(s, u.id)[0]
        assert [h.action for h in subs.history(s, u.id)][-1] == "ACTIVATE"
        assert {"EXPIRE", "SUSPEND", "REACTIVATE", "EXTEND"} <= {h.action for h in subs.history(s, u.id)}
    run_sync(go)
