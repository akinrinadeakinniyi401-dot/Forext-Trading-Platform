"""Notifications are persisted as jobs so they survive restarts and are retried."""
from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.jobs.queue import enqueue


def notify(s: Session, telegram_id: int, text: str, buttons: Optional[list[list[dict]]] = None,
           dedupe_key: Optional[str] = None) -> None:
    enqueue(s, "send_message", {"chat_id": telegram_id, "text": text, "buttons": buttons}, dedupe_key=dedupe_key)


def notify_admin(s: Session, text: str, buttons: Optional[list[list[dict]]] = None,
                 dedupe_key: Optional[str] = None) -> None:
    admin = get_settings().admin_telegram_id
    if admin:
        notify(s, admin, text, buttons, dedupe_key)
