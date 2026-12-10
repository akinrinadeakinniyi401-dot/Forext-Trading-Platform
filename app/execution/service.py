"""Trade command lifecycle: validation, idempotent queueing, dispatch, result verification."""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.settings_store import get_setting, is_trading_halted
from app.database.models import (OpenPosition, RiskConfig, TerminalInstance, TradeCommand, TradeExecution,
                                 TradingAccount, User, VpsServer)
from app.database.session import utcnow
from app.monitoring.events import log_event
from app.strategies.base import EntryIntent
from app.subscriptions.service import entitlement

REDISPATCH_AFTER_SECONDS = 20


def _terminal_ok(s: Session, acct: TradingAccount) -> tuple[Optional[TerminalInstance], Optional[str]]:
    if acct.status != "ACTIVE":
        return None, f"account is {acct.status}"
    term = s.get(TerminalInstance, acct.terminal_id) if acct.terminal_id else None
    if term is None or term.account_id != acct.id:
        return None, "terminal assignment mismatch"
    if term.status != "ACTIVE":
        return None, f"terminal is {term.status}"
    srv = s.get(VpsServer, term.server_id)
    if srv is None or srv.approval_status != "APPROVED" or srv.health_status != "ONLINE":
        return None, "execution server unavailable"
    return term, None


def can_open_new(s: Session, acct: TradingAccount) -> tuple[bool, str]:
    """All gates for NEW entries (closing/risk-reducing commands bypass these)."""
    settings = get_settings()
    if is_trading_halted(s):
        return False, "emergency trading suspension is active"
    if acct.trading_status != "ACTIVE":
        return False, f"trading status is {acct.trading_status}"
    _, err = _terminal_ok(s, acct)
    if err:
        return False, err
    ok, _ = entitlement(s, acct.user_id)
    if not ok:
        return False, "subscription inactive"
    if acct.is_demo is None:
        return False, "account type (demo/real) not yet verified"
    if not settings.is_live and not acct.is_demo:
        return False, "platform is in DEMO mode; real accounts are blocked"
    if settings.is_live and not acct.is_demo:
        user = s.get(User, acct.user_id)
        if user is None or user.live_consent_at is None:
            return False, "live trading consent not given"
    return True, "ok"


def _comment(cmd_id: str) -> str:
    return cmd_id.replace("-", "")[:12]


def _add_command(s: Session, acct: TradingAccount, term: TerminalInstance, key: str, kind: str, **kw) -> tuple[TradeCommand, bool]:
    existing = s.scalar(select(TradeCommand).where(TradeCommand.idempotency_key == key))
    if existing is not None:
        return existing, False
    ttl = kw.pop("ttl", get_settings().command_default_ttl_seconds)
    cmd = TradeCommand(idempotency_key=key, account_id=acct.id, user_id=acct.user_id, terminal_id=term.id,
                       server_id=term.server_id, kind=kind, expires_at=utcnow() + timedelta(seconds=ttl), **kw)
    try:
        with s.begin_nested():
            s.add(cmd)
            s.flush()
    except IntegrityError:
        return s.scalar(select(TradeCommand).where(TradeCommand.idempotency_key == key)), False
    return cmd, True


def queue_open(s: Session, acct: TradingAccount, symbol: str, intent: EntryIntent, volume: float,
               strategy_id: str, key: str, source: str = "STRATEGY", slippage_points: int = 10,
               ref_price: float = 0.0) -> tuple[Optional[TradeCommand], str]:
    ok, why = can_open_new(s, acct)
    if not ok:
        return None, why
    if not intent.sl or intent.sl <= 0:
        return None, "missing Stop Loss"
    term, _ = _terminal_ok(s, acct)
    cmd, created = _add_command(s, acct, term, key, "OPEN", symbol=symbol, direction=intent.direction, volume=volume,
                                sl=intent.sl, tp=intent.tp or 0.0, strategy_id=strategy_id, source=source,
                                payload={"deviation": int(slippage_points), "reason": intent.reason[:80], "ref_price": ref_price})
    return cmd, ("queued" if created else "duplicate ignored")


def queue_modify(s: Session, acct: TradingAccount, ticket: str, symbol: str, sl: Optional[float], tp: Optional[float],
                 key: str, strategy_id: Optional[str] = None, source: str = "STRATEGY") -> tuple[Optional[TradeCommand], str]:
    term, err = _terminal_ok(s, acct)
    if err:
        return None, err
    pos = s.scalar(select(OpenPosition).where(OpenPosition.account_id == acct.id, OpenPosition.ticket == ticket))
    if pos is None:
        return None, "position not found"
    if sl is not None and sl <= 0:
        return None, "refusing to remove Stop Loss"
    # SL may only tighten unless the caller is a user/admin (strategy rules never loosen stops)
    if source == "STRATEGY" and sl is not None and pos.sl:
        tighter = (sl > pos.sl) if pos.direction == "BUY" else (sl < pos.sl)
        if not tighter:
            return None, "Stop Loss would be loosened"
    cmd, created = _add_command(s, acct, term, key, "MODIFY", symbol=symbol, ticket=ticket, sl=sl, tp=tp,
                                strategy_id=strategy_id, source=source)
    return cmd, ("queued" if created else "duplicate ignored")


def queue_close(s: Session, acct: TradingAccount, ticket: str, key: str, volume: Optional[float] = None,
                strategy_id: Optional[str] = None, source: str = "STRATEGY") -> tuple[Optional[TradeCommand], str]:
    term, err = _terminal_ok(s, acct)
    if err:
        return None, err
    pos = s.scalar(select(OpenPosition).where(OpenPosition.account_id == acct.id, OpenPosition.ticket == ticket))
    if pos is None:
        return None, "position not found"
    kind = "PARTIAL_CLOSE" if volume and volume < pos.volume - 1e-12 else "CLOSE"
    cmd, created = _add_command(s, acct, term, key, kind, symbol=pos.symbol, ticket=ticket,
                                direction=pos.direction, volume=volume or pos.volume, strategy_id=strategy_id,
                                source=source, ttl=180)
    return cmd, ("queued" if created else "duplicate ignored")


def close_all(s: Session, acct: TradingAccount, source: str, token: str) -> int:
    n = 0
    for pos in s.scalars(select(OpenPosition).where(OpenPosition.account_id == acct.id)):
        cmd, _ = queue_close(s, acct, pos.ticket, f"closeall:{acct.id}:{token}:{pos.ticket}", source=source)
        n += 1 if cmd else 0
    return n


# ------------------------------------------------------------------------------ dispatch / results
def dispatch_for_server(s: Session, server_id: str, limit: int = 30) -> list[dict]:
    now = utcnow()
    out: list[dict] = []
    rows = s.scalars(select(TradeCommand).where(
        TradeCommand.server_id == server_id, TradeCommand.status.in_(("QUEUED", "DISPATCHED")),
        TradeCommand.expires_at > now).order_by(TradeCommand.created_at).limit(limit)).all()
    for cmd in rows:
        if cmd.status == "DISPATCHED" and cmd.dispatched_at and (now - cmd.dispatched_at).total_seconds() < REDISPATCH_AFTER_SECONDS:
            continue
        term = s.get(TerminalInstance, cmd.terminal_id)
        acct = s.get(TradingAccount, cmd.account_id)
        # Final isolation check at dispatch time: command must target this account's own terminal on this VPS.
        if term is None or acct is None or term.server_id != server_id or term.account_id != acct.id \
                or acct.terminal_id != term.id or term.status != "ACTIVE" or acct.status != "ACTIVE":
            continue
        cmd.status = "DISPATCHED"
        cmd.dispatched_at = now
        cmd.dispatch_count += 1
        out.append({
            "command_id": cmd.id, "idempotency_key": cmd.idempotency_key, "kind": cmd.kind,
            "terminal_id": cmd.terminal_id, "account_id": cmd.account_id, "user_id": cmd.user_id,
            "strategy_id": cmd.strategy_id, "symbol": cmd.symbol, "direction": cmd.direction, "volume": cmd.volume,
            "sl": cmd.sl, "tp": cmd.tp, "ticket": cmd.ticket, "magic": acct.magic_number,
            "comment": _comment(cmd.id), "deviation": (cmd.payload or {}).get("deviation", 10),
            "lookup_comment": (cmd.payload or {}).get("lookup_comment"),
            "expires_at": cmd.expires_at.isoformat(), "issued_at": now.isoformat(),
        })
    return out


def expire_commands(s: Session) -> int:
    n = 0
    now = utcnow()
    for cmd in s.scalars(select(TradeCommand).where(TradeCommand.status.in_(("QUEUED", "DISPATCHED")),
                                                    TradeCommand.expires_at <= now)):
        n += 1
        if cmd.status == "QUEUED":
            cmd.status, cmd.completed_at, cmd.error = "EXPIRED", now, "expired before dispatch"
        elif cmd.kind == "OPEN":
            # An order may or may not have been placed: never assume. Ask the terminal to look it up.
            cmd.status, cmd.error = "UNKNOWN", "no result received before expiry; lookup requested"
            acct = s.get(TradingAccount, cmd.account_id)
            term = s.get(TerminalInstance, cmd.terminal_id)
            if acct is not None and term is not None and term.status == "ACTIVE":
                _add_command(s, acct, term, f"lookup:{cmd.id}", "LOOKUP", symbol=cmd.symbol, ttl=300,
                             payload={"lookup_for": cmd.id, "lookup_comment": _comment(cmd.id)})
            log_event(s, "execution", f"OPEN command {cmd.id[:8]} unresolved; lookup requested", level="WARN",
                      account_id=cmd.account_id)
        elif cmd.kind == "LOOKUP":
            cmd.status, cmd.completed_at, cmd.error = "EXPIRED", now, "lookup unanswered"
        else:
            cmd.status, cmd.completed_at, cmd.error = "EXPIRED", now, "no result before expiry"
    return n


def handle_result(s: Session, res: dict, server_id: str) -> Optional[TradeCommand]:
    cmd = s.get(TradeCommand, str(res.get("command_id", "")))
    if cmd is None or cmd.server_id != server_id:
        return None  # unknown / belongs to another server: ignore
    if cmd.status in ("EXECUTED", "FAILED", "CANCELLED") and cmd.kind != "LOOKUP":
        return cmd   # duplicate delivery of the same result
    now = utcnow()
    ok = bool(res.get("ok"))
    cmd.result = {k: res.get(k) for k in ("ok", "ticket", "deal", "price", "volume", "sl", "tp", "error", "found", "retcode")}
    if cmd.kind == "LOOKUP":
        origin = s.get(TradeCommand, (cmd.payload or {}).get("lookup_for", ""))
        cmd.status, cmd.completed_at = "EXECUTED", now
        if origin is not None and origin.status == "UNKNOWN":
            if res.get("found") and res.get("ticket"):
                _record_open(s, origin, res)
                origin.status, origin.completed_at, origin.error = "EXECUTED", now, "confirmed by lookup"
            else:
                origin.status, origin.completed_at, origin.error = "FAILED", now, "lookup: order not found at broker"
        return cmd
    if cmd.kind == "OPEN":
        ticket, vol, price = res.get("ticket"), _f(res.get("volume")), _f(res.get("price"))
        if ok and ticket and vol and vol > 0 and price and price > 0:
            _record_open(s, cmd, res)
            cmd.status, cmd.completed_at = "EXECUTED", now
            if abs(vol - (cmd.volume or vol)) > 1e-9:
                cmd.error = f"partial fill {vol} of {cmd.volume}"
            if cmd.sl and not _f(res.get("sl")):
                log_event(s, "execution", "Position opened without SL; correcting", level="ERROR", account_id=cmd.account_id)
                acct = s.get(TradingAccount, cmd.account_id)
                term = s.get(TerminalInstance, cmd.terminal_id)
                if acct and term:
                    _add_command(s, acct, term, f"fixsl:{cmd.id}", "MODIFY", symbol=cmd.symbol, ticket=str(ticket),
                                 sl=cmd.sl, tp=cmd.tp, source="SYSTEM", ttl=300)
        elif ok:
            cmd.status, cmd.error = "UNKNOWN", "success reported without ticket/volume/price; needs reconciliation"
        else:
            cmd.status, cmd.completed_at, cmd.error = "FAILED", now, str(res.get("error", "rejected"))[:255]
        return cmd
    cmd.status = "EXECUTED" if ok else "FAILED"
    cmd.completed_at = now
    if not ok:
        cmd.error = str(res.get("error", "rejected"))[:255]
    return cmd


def _f(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _record_open(s: Session, cmd: TradeCommand, res: dict) -> None:
    if s.scalar(select(TradeExecution.id).where(TradeExecution.command_id == cmd.id)):
        return
    price = _f(res.get("price"))
    s.add(TradeExecution(command_id=cmd.id, account_id=cmd.account_id, ticket=str(res.get("ticket")),
                         deal_ticket=str(res.get("deal") or ""), symbol=cmd.symbol, direction=cmd.direction,
                         volume=_f(res.get("volume")), price=price, sl=_f(res.get("sl")), tp=_f(res.get("tp"))))
