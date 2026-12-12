from datetime import timedelta

from sqlalchemy import select

from app.bot import admin_screens as adm
from app.bot import user_screens as ui
from app.database.models import AdminAuditLog, Job, SubscriptionRequest, User
from app.database.session import run_sync, utcnow
from app.orchestrator import loops
from app.subscriptions import requests as subreq
from app.subscriptions import service as subs
from tests.helpers import make_user
from tests.integration.test_bot_flow import ADMIN, OTHER, USER, all_text, drain, press, say


def jobs(chat=None):
    return [j.payload for j in run_sync(lambda s: s.query(Job).order_by(Job.created_at).all(), write=False)
            if chat is None or j.payload.get("chat_id") == chat]


def buttons(payload):
    return [b["callback_data"] for row in (payload.get("buttons") or []) for b in row]


async def start(tid):
    await say(tid, "/start")
    await press(tid, "tos:yes")


async def test_user_requests_subscription_admin_is_notified_and_can_approve(tg):
    await start(USER)
    await press(USER, "menu:sub")
    shown = tg.edits[-1]
    assert "Request: 1 month" in str(shown[3]) and "sub:req:30" in str(shown[3])         # plan buttons are shown to the user
    await press(USER, "sub:req:30")
    assert "Request sent to the administrator" in tg.edits[-1][2]
    n = jobs(ADMIN)
    assert len(n) == 1 and "SUBSCRIPTION REQUEST" in n[0]["text"] and "1 month" in n[0]["text"] and str(USER) in n[0]["text"]
    approve, reject = buttons(n[0])
    assert approve.startswith("adm:rqa:") and reject.startswith("adm:rqr:")
    await drain()
    assert any("SUBSCRIPTION REQUEST" in t for t in tg.texts(ADMIN))
    await press(ADMIN, approve)
    assert "Approved 1 month" in tg.edits[-1][2]
    user = run_sync(lambda s: s.query(User).filter_by(telegram_id=USER).one(), write=False)
    ok, sub = run_sync(lambda s: subs.entitlement(s, user.id), write=False)
    assert ok and 29 <= (sub.expiry_date - utcnow()).days <= 30
    await drain()
    assert any("SUBSCRIPTION APPROVED" in t for t in tg.texts(USER))
    assert run_sync(lambda s: s.query(SubscriptionRequest).one().status, write=False) == "APPROVED"
    assert run_sync(lambda s: s.query(AdminAuditLog).filter_by(action="subscription_request_approved").count(), write=False) == 1


async def test_reject_notifies_user_and_has_a_short_cooldown(tg):
    await start(USER)
    await press(USER, "sub:req:7")
    rid = run_sync(lambda s: s.scalar(select(SubscriptionRequest.id)), write=False)
    await press(ADMIN, f"adm:rqr:{rid}")
    await drain()
    assert any("DECLINED" in t for t in tg.texts(USER))
    assert not run_sync(lambda s: subs.entitlement(s, s.query(User).filter_by(telegram_id=USER).one().id)[0], write=False)
    await press(USER, "sub:req:7")
    assert "wait a few minutes" in tg.edits[-1][2]
    run_sync(lambda s: setattr(s.query(SubscriptionRequest).one(), "decided_at", utcnow() - timedelta(minutes=11)))
    await press(USER, "sub:req:7")
    assert run_sync(lambda s: s.query(SubscriptionRequest).filter_by(status="PENDING").count(), write=False) == 1


async def test_duplicate_pending_requests_prevented_and_user_can_cancel(tg):
    await start(USER)
    await press(USER, "sub:req:30")
    await press(USER, "sub:req:90")
    assert "already have a request" in tg.edits[-1][2]
    assert run_sync(lambda s: s.query(SubscriptionRequest).count(), write=False) == 1 and len(jobs(ADMIN)) == 1
    assert "waiting for the administrator" in tg.edits[-1][2] and "Cancel my request" in str(tg.edits[-1][3])
    rid = run_sync(lambda s: s.scalar(select(SubscriptionRequest.id)), write=False)
    await press(OTHER, f"sub:can:{rid}")                                   # another user cannot cancel it
    assert run_sync(lambda s: s.get(SubscriptionRequest, rid).status, write=False) == "PENDING"
    await press(USER, f"sub:can:{rid}")
    assert run_sync(lambda s: s.get(SubscriptionRequest, rid).status, write=False) == "CANCELLED"


async def test_only_the_admin_can_decide_and_decisions_are_idempotent(tg):
    await start(USER)
    await start(OTHER)
    await press(USER, "sub:req:30")
    rid = run_sync(lambda s: s.scalar(select(SubscriptionRequest.id)), write=False)
    await press(OTHER, f"adm:rqa:{rid}")                                   # a normal user tries to approve (even their own)
    await press(USER, f"adm:rqa:{rid}")
    assert "Not authorised" in tg.edits[-1][2]
    assert run_sync(lambda s: s.get(SubscriptionRequest, rid).status, write=False) == "PENDING"
    await press(ADMIN, f"adm:rqa:{rid}")
    expiry1 = run_sync(lambda s: subs.latest(s, s.query(User).filter_by(telegram_id=USER).one().id).expiry_date, write=False)
    await press(ADMIN, f"adm:rqa:{rid}")                                   # double tap / second notification
    assert "already approved" in tg.edits[-1][2]
    await press(ADMIN, f"adm:rqr:{rid}")
    assert "already approved" in tg.edits[-1][2]
    expiry2 = run_sync(lambda s: subs.latest(s, s.query(User).filter_by(telegram_id=USER).one().id).expiry_date, write=False)
    assert expiry1 == expiry2                                              # not extended twice


async def test_existing_subscriber_can_request_an_upgrade_and_it_extends(tg):
    run_sync(lambda s: subs.activate(s, make_user(s, USER), 10, ADMIN))
    await press(USER, "menu:sub")
    assert "Extend / upgrade: 3 months" in str(tg.edits[-1][3])
    await press(USER, "sub:req:90")
    rid = run_sync(lambda s: s.scalar(select(SubscriptionRequest.id)), write=False)
    await press(ADMIN, f"adm:rqa:{rid}")
    sub = run_sync(lambda s: subs.latest(s, s.query(User).filter_by(telegram_id=USER).one().id), write=False)
    assert 99 <= (sub.expiry_date - utcnow()).days <= 100


async def test_admin_sees_admin_panel_button_and_requests_everyone_else_does_not(tg):
    await start(ADMIN)
    await say(ADMIN, "/menu")
    admin_menu = str(tg.sent[-1][2])
    assert "adm:home" in admin_menu and "adm:reqs" in admin_menu and "Admin Panel" in admin_menu
    await start(USER)
    await say(USER, "/menu")
    assert "adm:" not in str(tg.sent[-1][2])
    await say(USER, "/admin")
    assert "Not authorised" in tg.sent[-1][1]
    await press(USER, "sub:req:30")
    await say(ADMIN, "/requests")
    assert "SUBSCRIPTION REQUESTS" in tg.sent[-1][1] and str(USER) in tg.sent[-1][1]
    await say(ADMIN, "/admin")
    assert "Subscription Requests: 1" in tg.sent[-1][1]
    await say(USER, "/subscription")
    assert "SUBSCRIPTION" in tg.sent[-1][1]


async def test_command_menu_published_with_admin_commands_only_for_admin(tg):
    await loops.commands_loop()
    scopes = {chat: cmds for chat, cmds in tg.commands}
    assert None in scopes and "subscription" in scopes[None] and "admin" not in scopes[None]
    assert ADMIN in scopes and {"admin", "requests", "users", "servers", "pending", "strategies", "trading_status", "system_health", "alerts"} <= set(scopes[ADMIN])


def test_request_validation():
    def go(s):
        u = make_user(s, 5)
        assert subreq.create_request(s, u, 12345)[0] is None                 # unknown plan
        req, msg = subreq.create_request(s, u, 30)
        assert msg == "sent"
        assert subreq.decide(s, ADMIN, "nope", True)[0] is False
        assert subreq.decide(s, ADMIN, req.id, False)[0] is True
    run_sync(go)
