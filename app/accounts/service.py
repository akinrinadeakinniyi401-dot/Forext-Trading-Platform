"""Account linking, credential storage (encrypted), ownership checks and disconnection."""
from __future__ import annotations

import re
import secrets
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.security import get_cipher, login_hash, mask_login
from app.database.models import (Broker, EncryptedCredential, PendingConnection, RiskConfig, TerminalAssignment,
                                 TerminalInstance, TradeCommand, TradingAccount, User)
from app.database.session import utcnow
from app.monitoring.events import log_event
from app.vps_manager import service as vps

log = get_logger("accounts")
_LOGIN_RE = re.compile(r"^\d{4,12}$")
_SERVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{2,63}$")


class AccountError(Exception):
    """Safe-to-display error."""


def validate_login(value: str) -> str:
    v = value.strip()
    if not _LOGIN_RE.match(v):
        raise AccountError("The account number must be 4-12 digits (your MT4/MT5 login number).")
    return v


def validate_server(value: str) -> str:
    v = value.strip()
    if not _SERVER_RE.match(v):
        raise AccountError("That does not look like a broker server name. Copy it exactly from your broker.")
    return v


def validate_password(value: str) -> str:
    if not value or len(value) > 100 or "\n" in value:
        raise AccountError("The password format is not valid.")
    return value


def new_magic(s: Session) -> int:
    for _ in range(20):
        m = secrets.randbelow(2_000_000_000 - 10_000_000) + 10_000_000
        if not s.scalar(select(TradingAccount.id).where(TradingAccount.magic_number == m)):
            return m
    raise AccountError("Could not allocate a unique account identifier")


def get_account_for_user(s: Session, user: User, account_id: str) -> Optional[TradingAccount]:
    """Ownership-checked lookup. Never fetch accounts by id alone on behalf of a user."""
    acct = s.get(TradingAccount, account_id)
    if acct is None or acct.user_id != user.id or acct.status == "REVOKED":
        return None
    return acct


def user_accounts(s: Session, user: User) -> list[TradingAccount]:
    return list(s.scalars(select(TradingAccount).where(TradingAccount.user_id == user.id,
                                                       TradingAccount.status != "REVOKED")
                          .order_by(TradingAccount.created_at)))


def begin_link(s: Session, user: User, platform: str, broker_code: str) -> tuple[PendingConnection, Optional[TerminalInstance]]:
    broker = s.scalar(select(Broker).where(Broker.code == broker_code, Broker.enabled.is_(True)))
    if broker is None or platform not in (broker.platforms or []):
        raise AccountError("That broker/platform combination is not supported.")
    pending = vps.create_pending(s, user, platform, broker)       # reuses an open request: retries never duplicate
    if pending.status == "SLOT_RESERVED":
        term = vps.ensure_reservation(s, pending)                  # keeps (and refreshes) the existing slot or repairs it
    else:
        term = vps.reserve_slot(s, pending)
    if term is None:
        vps.check_capacity_alerts(s)
    return pending, term


def check_link_session(s: Session, user: User, pending_id: str) -> tuple[bool, str]:
    """Is this conversation still backed by a live reservation? Called at EVERY linking step so that a user is never
    asked for (or allowed to send) a password for a reservation that no longer exists. Also keeps the slot alive."""
    pending = s.get(PendingConnection, pending_id) if pending_id else None
    if pending is None or pending.user_id != user.id:
        return False, "This linking session is no longer active. Please start again."
    if pending.status == "SLOT_RESERVED":
        if vps.ensure_reservation(s, pending) is not None:
            return True, "ok"
        return False, ("Your trading slot is no longer available, so no details were saved. You are back in the queue and will "
                       "be notified when a slot is free.")
    if pending.status in ("EXPIRED", "CANCELLED"):
        return False, "Your reserved slot has expired. Please start again."
    if pending.status == "WAITING_FOR_SERVER":
        return False, "No trading slot is available yet. You will be notified when one is free; please do not send any passwords yet."
    return False, "This linking session is no longer active. Please start again."


def submit_credentials(s: Session, user: User, pending_id: str, login: str, server: str, password: str) -> TradingAccount:
    pending = s.get(PendingConnection, pending_id)
    if pending is None or pending.user_id != user.id:
        raise AccountError("This linking request is no longer active. Please start again.")
    if pending.status != "SLOT_RESERVED":
        _, why = check_link_session(s, user, pending_id)
        raise AccountError(why)
    term = vps.ensure_reservation(s, pending)           # refreshes the slot, or repairs/re-queues if it was lost
    if term is None:
        raise AccountError("Your trading slot is no longer available, so nothing was saved or connected. You are back in the "
                           "queue and will be notified when a slot is free.")
    login = validate_login(login)
    server = validate_server(server)
    validate_password(password)
    broker = s.get(Broker, pending.broker_id)
    lh = login_hash(pending.platform, broker.code, server, login)
    if s.scalar(select(TradingAccount.id).where(TradingAccount.login_hash == lh, TradingAccount.status != "REVOKED")):
        raise AccountError("This trading account is already connected.")
    acct = TradingAccount(user_id=user.id, broker_id=broker.id, platform=pending.platform,
                          label=pending.label or f"{broker.name} {pending.platform}", login_masked=mask_login(login),
                          login_hash=lh, server_name=server, status="CONNECTING", trading_status="OFF",
                          magic_number=new_magic(s), terminal_id=term.id)
    s.add(acct)
    s.flush()
    cipher = get_cipher()
    s.add(EncryptedCredential(account_id=acct.id, key_id=cipher.current_key_id,
                              ciphertext=cipher.encrypt({"login": login, "server": server, "password": password},
                                                        aad=acct.id)))
    s.add(RiskConfig(account_id=acct.id))
    term.account_id = acct.id
    term.status = "CONNECTING"
    term.desired_state = "RUNNING"
    term.reserved_until = None
    term.connect_requested_at = utcnow()
    s.add(TerminalAssignment(terminal_id=term.id, account_id=acct.id, reason="linked"))
    pending.status = "COMPLETED"
    log_event(s, "account", "Account link submitted", account_id=acct.id, server_id=term.server_id)
    log.info("link submitted account=%s platform=%s broker=%s requested_server=%s login=%s terminal=%s vps=%s (password stored encrypted, never logged)",
             acct.id[:8], pending.platform, broker.code, server, acct.login_masked, term.id[:8], term.server_id[:8])
    return acct


def cancel_pending(s: Session, user: User, pending_id: str) -> bool:
    p = s.get(PendingConnection, pending_id)
    if p is None or p.user_id != user.id or p.status not in ("WAITING_FOR_SERVER", "SLOT_RESERVED"):
        return False
    if p.terminal_id:
        term = s.get(TerminalInstance, p.terminal_id)
        if term is not None and term.status == "RESERVED":
            vps.release_terminal(s, term, "link cancelled by user", pending_outcome=None)
    p.status, p.terminal_id = "CANCELLED", None
    vps.process_pending(s)
    return True


def get_credentials_for_terminal(s: Session, server_id: str, terminal_id: str) -> Optional[dict]:
    """Decrypt credentials for the terminal's assigned VPS only."""
    term = s.get(TerminalInstance, terminal_id)
    if term is None or term.server_id != server_id or not term.account_id or term.desired_state != "RUNNING":
        return None
    acct = s.get(TradingAccount, term.account_id)
    if acct is None or acct.status == "REVOKED" or acct.terminal_id != term.id:
        return None
    cred = s.scalar(select(EncryptedCredential).where(EncryptedCredential.account_id == acct.id))
    if cred is None or cred.revoked_at is not None or not cred.ciphertext:
        return None
    data = get_cipher().decrypt(cred.ciphertext, aad=acct.id)
    log_event(s, "security", "Credentials released to assigned terminal", account_id=acct.id, server_id=server_id)
    log.info("credentials released to VPS=%s terminal=%s requested_server=%s login=%s (secret values not logged)", server_id[:8],
             terminal_id[:8], data["server"], acct.login_masked)
    return {"login": data["login"], "server": data["server"], "password": data["password"],
            "platform": acct.platform, "account_id": acct.id}


def disconnect_account(s: Session, acct: TradingAccount, reason: str = "user request") -> None:
    """Revoke credentials, stop trading, and ask the VPS to stop and wipe the terminal."""
    acct.status = "REVOKED"
    acct.trading_status = "OFF"
    acct.revoked_at = utcnow()
    cred = s.scalar(select(EncryptedCredential).where(EncryptedCredential.account_id == acct.id))
    if cred is not None:
        cred.ciphertext = ""
        cred.revoked_at = utcnow()
    s.execute(update(TradeCommand).where(TradeCommand.account_id == acct.id, TradeCommand.status == "QUEUED")
              .values(status="CANCELLED", error="account disconnected"))
    term = s.get(TerminalInstance, acct.terminal_id) if acct.terminal_id else None
    if term is not None and term.status not in ("RELEASED", "FAILED"):
        term.desired_state = "STOPPED"
        term.status = "STOPPING"
        term.last_error = None
    log_event(s, "account", f"Account disconnected ({reason})", account_id=acct.id)
