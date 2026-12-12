"""VPS registry, enrollment, capacity management, slot allocation and pending connections."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import (derive_agent_secret, hash_enrollment_token, new_enrollment_token)
from app.core.settings_store import get_setting
from app.database.models import (Broker, PendingConnection, TerminalInstance, TradingAccount, User,
                                 VpsEnrollmentToken, VpsServer)
from app.database.session import utcnow
from app.monitoring.events import audit, log_event
from app.notifications.service import notify, notify_admin

# Terminal statuses that occupy a slot on a VPS.
SLOT_STATUSES = ("RESERVED", "CONNECTING", "ACTIVE", "DISCONNECTED", "UNAVAILABLE", "STOPPING")
PENDING_STATUSES = ("RESERVED", "CONNECTING")


class EnrollmentError(Exception):
    pass


# --------------------------------------------------------------------------- enrollment
def create_enrollment_token(s: Session, admin_id: int, server_name: str) -> tuple[str, datetime]:
    name = server_name.strip()[:64]
    if not name:
        raise EnrollmentError("Server name is required")
    if s.scalar(select(VpsServer.id).where(VpsServer.name == name)):
        raise EnrollmentError("A server with this name already exists")
    token = new_enrollment_token()
    exp = utcnow() + timedelta(minutes=get_settings().enrollment_token_ttl_minutes)
    s.add(VpsEnrollmentToken(token_hash=hash_enrollment_token(token), server_name=name, created_by=admin_id,
                             expires_at=exp))
    audit(s, admin_id, "vps_token_created", name)
    return token, exp


def validate_token(s: Session, token: str) -> Optional[VpsEnrollmentToken]:
    row = s.scalar(select(VpsEnrollmentToken).where(VpsEnrollmentToken.token_hash == hash_enrollment_token(token)))
    if row is None or row.used_at is not None or row.expires_at < utcnow():
        return None
    return row


def enroll_server(s: Session, token: str, info: dict) -> tuple[VpsServer, str]:
    """Consume a single-use token (atomic compare-and-set) and register the server."""
    row = validate_token(s, token)
    if row is None:
        raise EnrollmentError("Invalid, expired or already-used enrollment token")
    res = s.execute(update(VpsEnrollmentToken).where(VpsEnrollmentToken.id == row.id,
                                                      VpsEnrollmentToken.used_at.is_(None))
                    .values(used_at=utcnow()))
    if res.rowcount != 1:
        raise EnrollmentError("Enrollment token already used")
    name = row.server_name
    if s.scalar(select(VpsServer.id).where(VpsServer.name == name)):
        name = f"{name}-{utcnow().strftime('%H%M%S')}"
    server = VpsServer(
        name=name, host=str(info.get("host", ""))[:64], hostname=str(info.get("hostname", ""))[:128],
        os=str(info.get("os", ""))[:128], cpu_cores=_int(info.get("cpu_cores")), ram_mb=_int(info.get("ram_mb")),
        storage_gb=_int(info.get("storage_gb")), agent_version=str(info.get("agent_version", ""))[:32],
        approval_status="PENDING_APPROVAL", health_status="ONLINE", last_heartbeat=utcnow(),
        resources={"templates": info.get("templates", [])}, max_terminals=0)
    s.add(server)
    s.flush()
    row.used_by_server_id = server.id
    log_event(s, "vps", f"Server {server.name} enrolled (pending approval)", server_id=server.id)
    hint = suggested_capacity(server)
    notify_admin(s, f"NEW VPS REGISTERED\n\nServer: {server.name}\nOS: {server.os}\nCPU cores: {server.cpu_cores}\n"
                    f"RAM: {server.ram_mb} MB\nStatus: ONLINE_PENDING_APPROVAL\n\n"
                    f"Open /servers to set capacity (rough starting estimate: {hint}) and approve it. "
                    f"Capacity must be confirmed by real load testing.")
    return server, derive_agent_secret(server.id, server.secret_version)


def _int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def suggested_capacity(server: VpsServer) -> int:
    """A deliberately conservative *starting* estimate only. The administrator decides the real value."""
    cores = server.cpu_cores or 1
    ram_gb = (server.ram_mb or 2048) / 1024
    return max(1, int(min(cores, (ram_gb - 1.5) / 0.6)))


# --------------------------------------------------------------------------- capacity
def server_usage(s: Session, server: VpsServer) -> dict:
    rows = dict(s.execute(select(TerminalInstance.status, func.count()).where(
        TerminalInstance.server_id == server.id, TerminalInstance.status.in_(SLOT_STATUSES))
        .group_by(TerminalInstance.status)).all())
    active = sum(rows.get(k, 0) for k in ("ACTIVE", "DISCONNECTED", "UNAVAILABLE"))
    pending = sum(rows.get(k, 0) for k in PENDING_STATUSES)
    stopping = rows.get("STOPPING", 0)
    used = active + pending + stopping
    return {"active": active, "pending": pending, "stopping": stopping, "used": used,
            "available": max(0, server.max_terminals - used)}


def capacity_label(server: VpsServer, usage: dict) -> str:
    if server.approval_status != "APPROVED":
        return server.approval_status
    if server.health_status != "ONLINE":
        return "OFFLINE"
    return "FULL" if usage["available"] <= 0 else "AVAILABLE"


def total_available_slots(s: Session) -> int:
    total = 0
    for srv in s.scalars(select(VpsServer).where(VpsServer.approval_status == "APPROVED",
                                                 VpsServer.health_status == "ONLINE")):
        total += server_usage(s, srv)["available"]
    return total


def _supports(server: VpsServer, platform: str, broker_code: str) -> bool:
    templates = (server.resources or {}).get("templates")
    if not templates:
        return True  # agent did not report templates; admin responsible
    return platform in templates or f"{platform}:{broker_code}" in templates


def _next_slot_number(s: Session, server_id: str) -> int:
    used = set(s.scalars(select(TerminalInstance.slot_number).where(
        TerminalInstance.server_id == server_id, TerminalInstance.status.in_(SLOT_STATUSES))))
    n = 1
    while n in used:
        n += 1
    return n


def _pick_server(s: Session, platform: str, broker_code: str, only_server: str | None = None) -> Optional[VpsServer]:
    best, best_ratio = None, 2.0
    q = select(VpsServer).where(VpsServer.approval_status == "APPROVED", VpsServer.health_status == "ONLINE")
    if only_server:
        q = q.where(VpsServer.id == only_server)
    for srv in s.scalars(q):
        u = server_usage(s, srv)
        if u["available"] <= 0 or not _supports(srv, platform, broker_code):
            continue
        ratio = u["used"] / max(srv.max_terminals, 1)
        if ratio < best_ratio:
            best, best_ratio = srv, ratio
    return best


def active_reservation(s: Session, pending: PendingConnection) -> Optional[TerminalInstance]:
    """The live RESERVED terminal that belongs to this pending request, if any."""
    if not pending.terminal_id:
        return None
    t = s.get(TerminalInstance, pending.terminal_id)
    return t if t is not None and t.status == "RESERVED" and t.pending_id == pending.id else None


def touch_reservation(term: TerminalInstance) -> None:
    """Sliding expiry: every user step in the linking flow keeps the slot alive."""
    term.reserved_until = utcnow() + timedelta(minutes=get_settings().slot_reservation_minutes)


def reserve_slot(s: Session, pending: PendingConnection, only_server: str | None = None) -> Optional[TerminalInstance]:
    existing = active_reservation(s, pending)
    if existing is not None:                    # idempotent: a retry never creates a second reservation
        touch_reservation(existing)
        return existing
    broker = s.get(Broker, pending.broker_id)
    srv = _pick_server(s, pending.platform, broker.code, only_server)
    if srv is None:
        return None
    term = TerminalInstance(server_id=srv.id, slot_number=_next_slot_number(s, srv.id), platform=pending.platform,
                            broker_id=pending.broker_id, status="RESERVED", pending_id=pending.id,
                            user_id=pending.user_id,
                            reserved_until=utcnow() + timedelta(minutes=get_settings().slot_reservation_minutes))
    try:
        with s.begin_nested():
            s.add(term)
            s.flush()
    except IntegrityError:                      # concurrent double-tap: the other reservation wins
        s.expire_all()
        return s.scalar(select(TerminalInstance).where(TerminalInstance.pending_id == pending.id,
                                                       TerminalInstance.status == "RESERVED"))
    pending.status = "SLOT_RESERVED"
    pending.terminal_id = term.id
    check_capacity_alerts(s)
    return term


def ensure_reservation(s: Session, pending: PendingConnection) -> Optional[TerminalInstance]:
    """Return a valid reservation for a SLOT_RESERVED request, repairing it if the terminal vanished.
    If no slot can be found the request goes back to the queue (never left in a half-state)."""
    term = active_reservation(s, pending)
    if term is not None:
        touch_reservation(term)
        return term
    if pending.status != "SLOT_RESERVED":
        return None
    pending.terminal_id = None
    term = reserve_slot(s, pending)
    if term is None:
        pending.status = "WAITING_FOR_SERVER"
        log_event(s, "capacity", "Lost reservation could not be re-created; request re-queued", level="WARN")
    return term


def release_terminal(s: Session, term: TerminalInstance, reason: str, status: str = "RELEASED",
                     pending_outcome: Optional[str] = "WAITING_FOR_SERVER") -> None:
    """Free a slot. If a pending request still points at it, that request is moved to ``pending_outcome``
    (default: back to the queue) so a request can never be left SLOT_RESERVED without a reserved terminal."""
    if term.status in ("RELEASED", "FAILED"):
        return
    if term.pending_id and pending_outcome:
        p = s.get(PendingConnection, term.pending_id)
        if p is not None and p.status == "SLOT_RESERVED" and p.terminal_id == term.id:
            p.status, p.terminal_id = pending_outcome, None
    term.status = status
    term.desired_state = "STOPPED"
    term.released_at = utcnow()
    term.last_error = reason[:255]
    log_event(s, "vps", f"Terminal slot {term.slot_number} released: {reason}", server_id=term.server_id)
    from app.database.models import TerminalAssignment
    for a in s.scalars(select(TerminalAssignment).where(TerminalAssignment.terminal_id == term.id,
                                                        TerminalAssignment.ended_at.is_(None))):
        a.ended_at = utcnow()
        a.reason = reason[:64]
    s.flush()


def check_capacity_alerts(s: Session) -> None:
    """Admin alerts when a server becomes full, and when users are waiting with no capacity."""
    for srv in s.scalars(select(VpsServer).where(VpsServer.approval_status == "APPROVED")):
        u = server_usage(s, srv)
        if srv.max_terminals > 0 and u["available"] <= 0 and not srv.full_alert_sent:
            srv.full_alert_sent = True
            waiting = s.scalar(select(func.count()).select_from(PendingConnection).where(
                PendingConnection.status == "WAITING_FOR_SERVER"))
            extra = "New account connections are waiting.\n\n" if waiting else ""
            notify_admin(s, f"VPS CAPACITY ALERT\n\nServer: {srv.name}\n\nConfigured capacity: {srv.max_terminals}\n"
                            f"Active terminals: {u['active']}\nPending terminals: {u['pending']}\n"
                            f"Available slots: 0\n\n{extra}Purchase and register another Windows VPS to continue "
                            f"accepting connections.", dedupe_key=f"full:{srv.id}:{utcnow():%Y%m%d%H%M}")
            log_event(s, "capacity", f"Server {srv.name} is FULL", level="WARN", server_id=srv.id)
        elif u["available"] > 0 and srv.full_alert_sent:
            srv.full_alert_sent = False
    waiting = s.scalar(select(func.count()).select_from(PendingConnection).where(
        PendingConnection.status == "WAITING_FOR_SERVER")) or 0
    if waiting and total_available_slots(s) == 0:
        notify_admin(s, f"CAPACITY ALERT\n\n{waiting} account connection(s) are waiting for a server and no "
                        f"terminal slots are available.\n\nPurchase and register another Windows VPS "
                        f"(use /servers > Add VPS), or raise a server's capacity if load testing allows.",
                     dedupe_key=f"waiting:{waiting}:{utcnow():%Y%m%d%H}")


# --------------------------------------------------------------------------- pending connections
def create_pending(s: Session, user: User, platform: str, broker: Broker, label: str | None = None,
                   preferences: dict | None = None) -> PendingConnection:
    existing = s.scalar(select(PendingConnection).where(
        PendingConnection.user_id == user.id, PendingConnection.platform == platform,
        PendingConnection.broker_id == broker.id,
        PendingConnection.status.in_(("WAITING_FOR_SERVER", "SLOT_RESERVED"))))
    if existing:
        return existing
    p = PendingConnection(user_id=user.id, platform=platform, broker_id=broker.id, label=label,
                          preferences=preferences or {})
    try:
        with s.begin_nested():
            s.add(p)
            s.flush()
    except IntegrityError:                      # concurrent duplicate tap: reuse the request that won
        s.expire_all()
        return s.scalar(select(PendingConnection).where(
            PendingConnection.user_id == user.id, PendingConnection.platform == platform,
            PendingConnection.broker_id == broker.id, PendingConnection.status.in_(("WAITING_FOR_SERVER", "SLOT_RESERVED"))))
    return p


def process_pending(s: Session) -> int:
    """Assign freed/new capacity to waiting requests in FIFO order and tell the users."""
    if not get_setting(s, "auto_assign_pending", True):
        return 0
    assigned = 0
    for p in s.scalars(select(PendingConnection).where(PendingConnection.status == "WAITING_FOR_SERVER")
                       .order_by(PendingConnection.created_at)):
        term = reserve_slot(s, p)
        if term is None:
            continue
        assigned += 1
        user = s.get(User, p.user_id)
        p.notified_at = utcnow()
        notify(s, user.telegram_id,
               "A TRADING SLOT IS NOW AVAILABLE\n\nYour account connection can now continue. "
               f"The slot is held for {get_settings().slot_reservation_minutes} minutes.",
               [[{"text": "Continue account linking", "callback_data": f"lnk:go:{p.id}"}]])
    return assigned


def admin_assign_pending(s: Session, pending_id: str, server_id: str, admin_id: int) -> tuple[bool, str]:
    p = s.get(PendingConnection, pending_id)
    if p is None or p.status != "WAITING_FOR_SERVER":
        return False, "Request is no longer waiting"
    term = reserve_slot(s, p, only_server=server_id)
    if term is None:
        return False, "That server cannot take this request (not approved/online, full or unsupported platform)"
    audit(s, admin_id, "assign_pending", pending_id, {"server_id": server_id})
    user = s.get(User, p.user_id)
    notify(s, user.telegram_id, "A TRADING SLOT IS NOW AVAILABLE\n\nYour account connection can now continue.",
           [[{"text": "Continue account linking", "callback_data": f"lnk:go:{p.id}"}]])
    return True, "Assigned"


def expire_reservations(s: Session) -> int:
    n = 0
    for term in list(s.scalars(select(TerminalInstance).where(TerminalInstance.status == "RESERVED",
                                                              TerminalInstance.reserved_until < utcnow()))):
        p = s.get(PendingConnection, term.pending_id) if term.pending_id else None
        was_reserved = p is not None and p.status == "SLOT_RESERVED" and p.terminal_id == term.id
        release_terminal(s, term, "reservation expired", pending_outcome="EXPIRED")
        if was_reserved:
            user = s.get(User, p.user_id)
            notify(s, user.telegram_id, "Your reserved trading slot expired because account details were not "
                                        "submitted in time. Use Connect Trading Account to start again.")
        n += 1
    return n


def reconcile_reservations(s: Session) -> dict[str, int]:
    """Self-healing sweep. Guarantees that failed/abandoned attempts never keep consuming capacity and that
    pending requests and terminals never disagree. Safe to run repeatedly."""
    fixed = {"pending_repaired": 0, "orphan_reservations": 0, "stuck_connecting": 0, "stuck_stopping": 0, "stale_requests": 0}
    now = utcnow()
    # 1. SLOT_RESERVED requests whose terminal is gone -> back to the queue
    for p in s.scalars(select(PendingConnection).where(PendingConnection.status == "SLOT_RESERVED")):
        if active_reservation(s, p) is None:
            p.status, p.terminal_id = "WAITING_FOR_SERVER", None
            fixed["pending_repaired"] += 1
    # 2. RESERVED terminals that no open request owns -> release (orphans)
    for term in list(s.scalars(select(TerminalInstance).where(TerminalInstance.status == "RESERVED"))):
        p = s.get(PendingConnection, term.pending_id) if term.pending_id else None
        if p is None or p.status != "SLOT_RESERVED" or p.terminal_id != term.id:
            release_terminal(s, term, "orphan reservation", pending_outcome=None)
            fixed["orphan_reservations"] += 1
    # 3. CONNECTING terminals without a live account never complete -> release
    for term in list(s.scalars(select(TerminalInstance).where(TerminalInstance.status == "CONNECTING"))):
        acct = s.get(TradingAccount, term.account_id) if term.account_id else None
        if acct is None or acct.status == "REVOKED":
            release_terminal(s, term, "connecting without a live account", pending_outcome=None)
            fixed["stuck_connecting"] += 1
    # 4. STOPPING terminals the VPS never confirmed (e.g. server offline) -> release after 60 min.
    #    Credentials are already revoked; when the agent returns it stops/wipes terminals the backend no longer lists.
    for term in list(s.scalars(select(TerminalInstance).where(TerminalInstance.status == "STOPPING",
                                                              TerminalInstance.last_status_at < now - timedelta(minutes=60)))):
        release_terminal(s, term, "stop not confirmed within 60 minutes", pending_outcome=None)
        fixed["stuck_stopping"] += 1
    # 5. requests that have been waiting for capacity for days
    cutoff = now - timedelta(days=get_settings().pending_request_max_days)
    for p in s.scalars(select(PendingConnection).where(PendingConnection.status == "WAITING_FOR_SERVER",
                                                       PendingConnection.created_at < cutoff)):
        p.status = "EXPIRED"
        user = s.get(User, p.user_id)
        notify(s, user.telegram_id, "Your pending account connection request expired after waiting for capacity. "
                                    "Use Connect Trading Account to request again.")
        fixed["stale_requests"] += 1
    if any(fixed.values()):
        log_event(s, "capacity", "Reservation reconcile: " + ", ".join(f"{k}={v}" for k, v in fixed.items() if v), level="WARN", data=fixed)
    return fixed


def admin_release_pending(s: Session, pending_id: str, admin_id: int) -> tuple[bool, str]:
    """Admin tool: cancel an open request and free its slot."""
    p = s.get(PendingConnection, pending_id)
    if p is None or p.status not in ("WAITING_FOR_SERVER", "SLOT_RESERVED"):
        return False, "Request is no longer open"
    if p.terminal_id:
        term = s.get(TerminalInstance, p.terminal_id)
        if term is not None and term.status == "RESERVED":
            release_terminal(s, term, "released by administrator", pending_outcome=None)
    p.status, p.terminal_id = "CANCELLED", None
    audit(s, admin_id, "release_pending", pending_id)
    user = s.get(User, p.user_id)
    notify(s, user.telegram_id, "Your pending account connection request was cancelled by the administrator. "
                                "Use Connect Trading Account to start again.")
    process_pending(s)
    return True, "Released"


# --------------------------------------------------------------------------- admin actions
def set_capacity(s: Session, server: VpsServer, n: int, admin_id: int) -> None:
    server.max_terminals = max(0, min(n, 200))
    audit(s, admin_id, "set_capacity", server.name, {"max_terminals": server.max_terminals})
    check_capacity_alerts(s)


def approve_server(s: Session, server: VpsServer, admin_id: int) -> tuple[bool, str]:
    if server.max_terminals <= 0:
        return False, "Set the terminal capacity first"
    server.approval_status = "APPROVED"
    audit(s, admin_id, "approve_server", server.name)
    log_event(s, "vps", f"Server {server.name} approved", server_id=server.id)
    process_pending(s)
    return True, "Approved"


def set_pause(s: Session, server: VpsServer, paused: bool, admin_id: int) -> None:
    server.approval_status = "PAUSED" if paused else "APPROVED"
    audit(s, admin_id, "pause_server" if paused else "resume_server", server.name)
    if not paused:
        process_pending(s)


# --------------------------------------------------------------------------- health monitoring
def monitor_servers(s: Session) -> None:
    cutoff = utcnow() - timedelta(seconds=get_settings().heartbeat_timeout_seconds)
    for srv in s.scalars(select(VpsServer).where(VpsServer.health_status == "ONLINE")):
        if srv.last_heartbeat is None or srv.last_heartbeat < cutoff:
            srv.health_status = "OFFLINE"
            affected = 0
            for term in s.scalars(select(TerminalInstance).where(
                    TerminalInstance.server_id == srv.id, TerminalInstance.status.in_(("ACTIVE", "CONNECTING", "DISCONNECTED")))):
                term.status = "UNAVAILABLE"
                affected += 1
                acct = s.get(TradingAccount, term.account_id) if term.account_id else None
                if acct and acct.status in ("ACTIVE", "CONNECTING", "DISCONNECTED"):
                    acct.status = "UNAVAILABLE"
                    user = s.get(User, acct.user_id)
                    notify(s, user.telegram_id,
                           f"ACCOUNT TEMPORARILY UNAVAILABLE\n\nAccount {acct.login_masked} ({acct.platform}) lost its "
                           f"execution server. New orders are paused. Stop Loss/Take Profit orders already placed at "
                           f"the broker remain active. We will tell you when it is restored.")
            if not srv.offline_alert_sent:
                srv.offline_alert_sent = True
                notify_admin(s, f"VPS OFFLINE\n\nServer: {srv.name}\nAffected terminals: {affected}\n"
                                f"Last heartbeat: {srv.last_heartbeat}\n\nAccounts will NOT be moved automatically. "
                                f"Check the VPS, then see docs/TROUBLESHOOTING.md.")
            log_event(s, "vps", f"Server {srv.name} OFFLINE", level="ERROR", server_id=srv.id)
