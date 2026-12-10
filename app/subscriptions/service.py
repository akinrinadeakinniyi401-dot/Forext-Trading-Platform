"""Subscription management and entitlement checks."""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Subscription, SubscriptionHistory, User
from app.database.session import utcnow


def _hist(s: Session, sub: Subscription, action: str, old, new, actor: int | None) -> None:
    s.add(SubscriptionHistory(subscription_id=sub.id, user_id=sub.user_id, action=action,
                              old_expiry=old, new_expiry=new, actor_telegram_id=actor))


def latest(s: Session, user_id: str) -> Optional[Subscription]:
    return s.scalar(select(Subscription).where(Subscription.user_id == user_id)
                    .order_by(Subscription.expiry_date.desc(), Subscription.created_at.desc()))


def entitlement(s: Session, user_id: str) -> tuple[bool, Optional[Subscription]]:
    sub = s.scalar(select(Subscription).where(Subscription.user_id == user_id, Subscription.status == "ACTIVE",
                                              Subscription.expiry_date > utcnow())
                   .order_by(Subscription.expiry_date.desc()))
    return (sub is not None), sub


def activate(s: Session, user: User, days: int, actor: int, sub_type: str = "STANDARD") -> Subscription:
    ok, sub = entitlement(s, user.id)
    if sub is not None:
        return extend(s, user, days, actor)
    now = utcnow()
    sub = Subscription(user_id=user.id, type=sub_type, start_date=now, expiry_date=now + timedelta(days=days),
                       status="ACTIVE")
    s.add(sub)
    s.flush()
    _hist(s, sub, "ACTIVATE", None, sub.expiry_date, actor)
    return sub


def extend(s: Session, user: User, days: int, actor: int) -> Subscription:
    sub = latest(s, user.id)
    if sub is None:
        return activate(s, user, days, actor)
    old = sub.expiry_date
    base = max(sub.expiry_date, utcnow()) if sub.status in ("ACTIVE", "EXPIRED") else utcnow()
    sub.expiry_date = base + timedelta(days=days)
    if sub.status in ("EXPIRED",):
        sub.status = "ACTIVE"
    _hist(s, sub, "EXTEND", old, sub.expiry_date, actor)
    return sub


def suspend(s: Session, user: User, actor: int) -> bool:
    sub = latest(s, user.id)
    if sub is None or sub.status != "ACTIVE":
        return False
    sub.status = "SUSPENDED"
    _hist(s, sub, "SUSPEND", sub.expiry_date, sub.expiry_date, actor)
    return True


def reactivate(s: Session, user: User, actor: int) -> bool:
    sub = latest(s, user.id)
    if sub is None or sub.status != "SUSPENDED":
        return False
    sub.status = "ACTIVE"
    _hist(s, sub, "REACTIVATE", sub.expiry_date, sub.expiry_date, actor)
    return True


def history(s: Session, user_id: str, limit: int = 20) -> list[SubscriptionHistory]:
    return list(s.scalars(select(SubscriptionHistory).where(SubscriptionHistory.user_id == user_id)
                          .order_by(SubscriptionHistory.at.desc()).limit(limit)))


def expire_due(s: Session) -> list[Subscription]:
    """Mark ACTIVE subscriptions past expiry as EXPIRED and return them (for notification/policy)."""
    rows = list(s.scalars(select(Subscription).where(Subscription.status == "ACTIVE",
                                                      Subscription.expiry_date <= utcnow())))
    for sub in rows:
        sub.status = "EXPIRED"
        _hist(s, sub, "EXPIRE", sub.expiry_date, sub.expiry_date, None)
    return rows
