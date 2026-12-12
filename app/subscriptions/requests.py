"""User subscription / upgrade requests: user asks, administrator approves or rejects from Telegram."""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import SubscriptionRequest, TradingAccount, User
from app.database.session import utcnow
from app.monitoring.events import audit, log_event
from app.notifications.service import notify, notify_admin
from app.subscriptions import service as subs

PLANS: list[tuple[int, str]] = [(7, "1 week"), (30, "1 month"), (90, "3 months")]
RESEND_COOLDOWN = timedelta(minutes=10)      # after a rejection/cancellation the user must wait a little before asking again


def plan_label(days: int) -> Optional[str]:
    return dict(PLANS).get(days)


def open_request(s: Session, user_id: str) -> Optional[SubscriptionRequest]:
    return s.scalar(select(SubscriptionRequest).where(SubscriptionRequest.user_id == user_id, SubscriptionRequest.status == "PENDING"))


def pending_requests(s: Session) -> list[SubscriptionRequest]:
    return list(s.scalars(select(SubscriptionRequest).where(SubscriptionRequest.status == "PENDING").order_by(SubscriptionRequest.created_at)))


def create_request(s: Session, user: User, days: int) -> tuple[Optional[SubscriptionRequest], str]:
    label = plan_label(days)
    if label is None:
        return None, "That plan is not available."
    existing = open_request(s, user.id)
    if existing is not None:
        return existing, "You already have a request waiting for the administrator."
    last = s.scalar(select(SubscriptionRequest).where(SubscriptionRequest.user_id == user.id, SubscriptionRequest.status.in_(("REJECTED", "CANCELLED")))
                    .order_by(SubscriptionRequest.decided_at.desc()))
    if last is not None and last.decided_at and utcnow() - last.decided_at < RESEND_COOLDOWN:
        return None, "Please wait a few minutes before sending another request."
    req = SubscriptionRequest(user_id=user.id, plan_days=days, plan_label=label)
    try:
        with s.begin_nested():
            s.add(req)
            s.flush()
    except IntegrityError:
        s.expire_all()
        return open_request(s, user.id), "You already have a request waiting for the administrator."
    ok, sub = subs.entitlement(s, user.id)
    n_acc = s.query(TradingAccount).filter(TradingAccount.user_id == user.id, TradingAccount.status != "REVOKED").count()
    current = f"ACTIVE until {sub.expiry_date:%Y-%m-%d %H:%M} UTC" if ok else "none / expired"
    who = f"@{user.username}" if user.username else (user.first_name or "user")
    notify_admin(s, f"SUBSCRIPTION REQUEST\n\nUser: {who} ({user.telegram_id})\nRequested: {label} ({days} days)\n"
                    f"Current subscription: {current}\nConnected accounts: {n_acc}\nRequested: {req.created_at:%Y-%m-%d %H:%M} UTC",
                 [[{"text": "✅ Approve", "callback_data": f"adm:rqa:{req.id}"}, {"text": "❌ Reject", "callback_data": f"adm:rqr:{req.id}"}]],
                 dedupe_key=f"subreq:{req.id}")
    log_event(s, "subscription", f"Subscription request {label} from {user.telegram_id}")
    return req, "sent"


def cancel_request(s: Session, user: User, req_id: str) -> bool:
    req = s.get(SubscriptionRequest, req_id)
    if req is None or req.user_id != user.id or req.status != "PENDING":
        return False
    req.status, req.decided_at = "CANCELLED", utcnow()
    return True


def decide(s: Session, admin_id: int, req_id: str, approve: bool) -> tuple[bool, str]:
    """Idempotent: only a PENDING request can be decided, so double taps or two admin messages are harmless."""
    req = s.get(SubscriptionRequest, req_id)
    if req is None:
        return False, "Request not found."
    if req.status != "PENDING":
        return False, f"This request was already {req.status.lower()}."
    user = s.get(User, req.user_id)
    req.status = "APPROVED" if approve else "REJECTED"
    req.decided_at, req.decided_by = utcnow(), admin_id
    if approve:
        sub = subs.extend(s, user, req.plan_days, admin_id) if subs.latest(s, user.id) else subs.activate(s, user, req.plan_days, admin_id)
        notify(s, user.telegram_id, f"SUBSCRIPTION APPROVED\n\nYour {req.plan_label} subscription is active until {sub.expiry_date:%Y-%m-%d %H:%M} UTC.")
        msg = f"Approved {req.plan_label} for {user.telegram_id} (until {sub.expiry_date:%Y-%m-%d})."
    else:
        notify(s, user.telegram_id, f"SUBSCRIPTION REQUEST DECLINED\n\nYour request for {req.plan_label} was not approved. "
                                    f"Please contact the administrator if you have questions.")
        msg = f"Rejected request from {user.telegram_id}."
    audit(s, admin_id, "subscription_request_approved" if approve else "subscription_request_rejected", str(user.telegram_id),
          {"plan_days": req.plan_days})
    return True, msg
