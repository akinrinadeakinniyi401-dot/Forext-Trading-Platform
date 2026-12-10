"""Shared bot helpers: buttons, conversation state, user registry."""
from __future__ import annotations

import hashlib
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import ConversationState, User
from app.database.session import utcnow

Screen = tuple[str, list[list[dict]]]


def B(text: str, data: str) -> dict:
    assert len(data.encode()) <= 64, f"callback_data too long: {data}"
    return {"text": text, "callback_data": data}


def rows(*r: list[dict]) -> list[list[dict]]:
    return [list(x) for x in r if x]


def back(data: str = "menu:main", text: str = "« Back") -> list[dict]:
    return [B(text, data)]


def sym_hash(symbol: str) -> str:
    return hashlib.md5(symbol.encode()).hexdigest()[:8]  # noqa: S324 - not security relevant


def get_or_create_user(s: Session, telegram_id: int, username: Optional[str], first_name: Optional[str]) -> User:
    u = s.scalar(select(User).where(User.telegram_id == telegram_id))
    if u is None:
        u = User(telegram_id=telegram_id, username=(username or "")[:64], first_name=(first_name or "")[:128])
        s.add(u)
        s.flush()
    else:
        u.username = (username or u.username or "")[:64]
        u.first_name = (first_name or u.first_name or "")[:128]
    u.last_seen_at = utcnow()
    return u


def get_state(s: Session, telegram_id: int) -> tuple[Optional[str], dict]:
    row = s.get(ConversationState, telegram_id)
    return (row.state, dict(row.data or {})) if row else (None, {})


def set_state(s: Session, telegram_id: int, state: Optional[str], data: Optional[dict] = None) -> None:
    row = s.get(ConversationState, telegram_id)
    if row is None:
        s.add(ConversationState(telegram_id=telegram_id, state=state, data=data or {}))
    else:
        row.state, row.data = state, data or {}
        row.updated_at = utcnow()


def clear_state(s: Session, telegram_id: int) -> None:
    set_state(s, telegram_id, None, {})
