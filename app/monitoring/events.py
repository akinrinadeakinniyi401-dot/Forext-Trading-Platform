"""System event and admin audit logging (database)."""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.logging import redact
from app.database.models import AdminAuditLog, SystemEvent


def log_event(s: Session, category: str, message: str, level: str = "INFO",
              account_id: Optional[str] = None, server_id: Optional[str] = None,
              data: Optional[dict[str, Any]] = None) -> None:
    s.add(SystemEvent(category=category, level=level, message=redact(message)[:500],
                      account_id=account_id, server_id=server_id, data=data))


def audit(s: Session, admin_telegram_id: int, action: str, target: str | None = None,
          details: Optional[dict[str, Any]] = None) -> None:
    s.add(AdminAuditLog(admin_telegram_id=admin_telegram_id, action=action, target=target, details=details))
