"""Key/value system settings stored in the database."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.models import Setting

DEFAULTS: dict[str, Any] = {
    "trading_halt": {"active": False, "reason": None, "at": None},
    "expiry_policy": "STOP_NEW_ONLY",  # STOP_NEW_ONLY | BROKER_SIDE_ONLY | CLOSE_AFTER_GRACE
    "expiry_grace_hours": 24,
    "auto_assign_pending": True,
    "tos_version": "1.0",
}


def get_setting(s: Session, key: str, default: Any = None) -> Any:
    row = s.get(Setting, key)
    if row is not None:
        return row.value
    return DEFAULTS.get(key, default)


def set_setting(s: Session, key: str, value: Any) -> None:
    row = s.get(Setting, key)
    if row is None:
        s.add(Setting(key=key, value=value))
    else:
        row.value = value
    s.flush()


def is_trading_halted(s: Session) -> bool:
    return bool(get_setting(s, "trading_halt")["active"])
