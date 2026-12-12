"""Administrator screens (only reachable for ADMIN_TELEGRAM_ID, enforced in the dispatcher and again here)."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.bot.ui import B, Screen, back, clear_state, rows, set_state
from app.core.config import get_settings
from app.core.settings_store import get_setting, set_setting
from app.database.models import (PendingConnection, Strategy, SystemEvent, TerminalInstance, TradeCommand, TradingAccount,
                                 User, VpsServer, Broker, OpenPosition, Job)
from app.database.session import utcnow
from app.monitoring.events import audit
from app.strategies.registry import STRATEGIES
from app.subscriptions import requests as subreq
from app.subscriptions import service as subs
from app.vps_manager import service as vps

ADM = "adm:home"


def _guard(admin_id: int) -> bool:
    return bool(admin_id) and admin_id == get_settings().admin_telegram_id


def panel(s: Session) -> Screen:
    total_users = s.scalar(select(func.count()).select_from(User)) or 0
    active_subs = len({u for (u,) in s.execute(select(User.id)) if subs.entitlement(s, u)[0]})
    by = dict(s.execute(select(TradingAccount.platform, func.count()).where(TradingAccount.status == "ACTIVE").group_by(TradingAccount.platform)).all())
    connected = s.scalar(select(func.count()).select_from(TradingAccount).where(TradingAccount.status.in_(("ACTIVE", "DISCONNECTED", "UNAVAILABLE")))) or 0
    pend = s.scalar(select(func.count()).select_from(PendingConnection).where(PendingConnection.status == "WAITING_FOR_SERVER")) or 0
    servers = list(s.scalars(select(VpsServer)))
    avail = vps.total_available_slots(s)
    trades = s.scalar(select(func.count()).select_from(OpenPosition)) or 0
    online = sum(1 for v in servers if v.health_status == "ONLINE")
    halt = get_setting(s, "trading_halt")
    health = "DEGRADED" if (servers and online < len(servers)) or halt["active"] else "OK"
    text = (f"ADMIN CONTROL PANEL\n\nMode: {get_settings().trading_mode.upper()}\nTotal Users: {total_users}\nActive Subscribers: {active_subs}\n"
            f"Connected Accounts: {connected}\nActive MT4 Accounts: {by.get('MT4', 0)}\nActive MT5 Accounts: {by.get('MT5', 0)}\n"
            f"Pending Connections: {pend}\nTotal VPS Servers: {len(servers)} ({online} online)\nAvailable Terminal Slots: {avail}\n"
            f"Active Trades: {trades}\nSystem Health: {health}{'  (EMERGENCY HALT ACTIVE)' if halt['active'] else ''}")
    n_req = len(subreq.pending_requests(s))
    text += f"\nSubscription Requests: {n_req}"
    return text, rows([B(f"Subscription Requests ({n_req})", "adm:reqs")], [B("VPS Management", "adm:srvs"), B("Pending", "adm:pend")], [B("Users", "adm:users"), B("Accounts", "adm:accts")],
                      [B("Strategies", "adm:strats"), B("Trading Status", "adm:trade")], [B("System Health", "adm:health"), B("Alerts", "adm:alerts")],
                      [B("Subscription policy", "adm:pol")])


# ------------------------------------------------------------------ servers
def servers_list(s: Session) -> Screen:
    srvs = list(s.scalars(select(VpsServer).order_by(VpsServer.registered_at)))
    lines, kb = [], []
    for v in srvs:
        u = vps.server_usage(s, v)
        lines.append(f"{v.name}: {vps.capacity_label(v, u)} · {u['used']}/{v.max_terminals} slots · {v.health_status}")
        kb.append([B(v.name, f"adm:srv:{v.id}")])
    return "VPS SERVERS\n\n" + ("\n".join(lines) or "No servers registered yet."), kb + [[B("➕ Add VPS", "adm:vpsadd")], back(ADM)]


def server_detail(s: Session, sid: str) -> Screen:
    v = s.get(VpsServer, sid)
    if v is None:
        return "Server not found.", rows(back("adm:srvs"))
    u = vps.server_usage(s, v)
    r = v.resources or {}
    text = (f"SERVER: {v.name}\n\nStatus: {v.approval_status} / {v.health_status} / {vps.capacity_label(v, u)}\nHost: {v.host}\nOS: {v.os}\n"
            f"CPU cores: {v.cpu_cores}   RAM: {v.ram_mb} MB   Storage: {v.storage_gb} GB\nAgent: {v.agent_version}\n"
            f"Configured capacity: {v.max_terminals}\nActive: {u['active']}  Pending: {u['pending']}  Available: {u['available']}\n"
            f"Load: CPU {r.get('cpu_pct', '?')}%  RAM {r.get('ram_pct', '?')}%  Disk {r.get('disk_pct', '?')}%\n"
            f"Last heartbeat: {v.last_heartbeat}\nTemplates: {', '.join(r.get('templates', [])) or 'not reported'}")
    kb = []
    if v.approval_status in ("PENDING_APPROVAL", "REJECTED"):
        kb.append([B("✅ Approve", f"adm:appr:{v.id}")])
    elif v.approval_status == "APPROVED":
        kb.append([B("⏸ Pause", f"adm:psv:{v.id}")])
    elif v.approval_status == "PAUSED":
        kb.append([B("▶ Resume", f"adm:rsm:{v.id}")])
    kb += [[B("Set capacity", f"adm:cap:{v.id}"), B("Assigned accounts", f"adm:sacc:{v.id}")], back("adm:srvs")]
    return text, kb


def server_accounts(s: Session, sid: str) -> Screen:
    v = s.get(VpsServer, sid)
    lines = []
    for t in s.scalars(select(TerminalInstance).where(TerminalInstance.server_id == sid, TerminalInstance.status.notin_(("RELEASED", "FAILED")))):
        a = s.get(TradingAccount, t.account_id) if t.account_id else None
        lines.append(f"#{t.slot_number} {t.platform} {t.status}" + (f" · {a.login_masked}" if a else " · (reserved)"))
    return f"ASSIGNED TERMINALS — {v.name if v else '?'}\n\n" + ("\n".join(lines) or "none"), rows(back(f"adm:srv:{sid}"))


def vps_add_prompt(s: Session, admin_id: int) -> Screen:
    set_state(s, admin_id, "adm_vpsname", {})
    return "ADD VPS\n\nSend a short name for the new server (e.g. Forex-VPS-02):", rows([B("Cancel", "adm:srvs")])


def vps_add_token(s: Session, admin_id: int, name: str) -> Screen:
    try:
        token, exp = vps.create_enrollment_token(s, admin_id, name)
    except vps.EnrollmentError as exc:
        return f"Cannot create token: {exc}", rows(back("adm:srvs"))
    clear_state(s, admin_id)
    base = get_settings().base_url or "https://YOUR-SERVICE.onrender.com"
    return (f"ENROLLMENT TOKEN for '{name.strip()}'\n\nToken (single use, expires {exp:%H:%M} UTC):\n{token}\n\n"
            f"1. Buy the Windows VPS and log in with Remote Desktop.\n2. Open PowerShell as Administrator.\n"
            f"3. Run:\n   Invoke-WebRequest {base}/agent/install.ps1 -OutFile install_vps.ps1\n"
            f"   powershell -ExecutionPolicy Bypass -File .\\install_vps.ps1 -BackendUrl {base} -Token {token}\n"
            f"4. When it finishes, open /servers, set capacity and approve the server.\n\nSee docs/VPS_SETUP.md. "
            f"Restrict RDP to your own IP address."), rows(back("adm:srvs"))


def cap_prompt(s: Session, admin_id: int, sid: str) -> Screen:
    set_state(s, admin_id, "adm_cap", {"server_id": sid})
    return "Send the maximum number of terminals this VPS may run (confirm by load testing, not guesswork):", rows([B("Cancel", f"adm:srv:{sid}")])


def cap_set(s: Session, admin_id: int, sid: str, text: str) -> Screen:
    v = s.get(VpsServer, sid)
    try:
        n = int(text.strip())
        if not 0 <= n <= 200:
            raise ValueError
    except ValueError:
        return "Please send a whole number between 0 and 200.", rows([B("Cancel", f"adm:srv:{sid}")])
    vps.set_capacity(s, v, n, admin_id)
    clear_state(s, admin_id)
    return server_detail(s, sid)


# ------------------------------------------------------------------ pending
def pending_list(s: Session) -> Screen:
    ps = list(s.scalars(select(PendingConnection).where(PendingConnection.status.in_(("WAITING_FOR_SERVER", "SLOT_RESERVED"))).order_by(PendingConnection.created_at)))
    lines, kb = [], []
    for p in ps:
        u, b = s.get(User, p.user_id), s.get(Broker, p.broker_id)
        extra = ""
        if p.status == "SLOT_RESERVED":
            t = vps.active_reservation(s, p)
            extra = f" · slot held until {t.reserved_until:%H:%M} UTC" if t and t.reserved_until else " · slot missing"
        lines.append(f"{p.status} · {u.telegram_id} · {p.platform} {b.name} · {p.created_at:%m-%d %H:%M}{extra}")
        if p.status == "WAITING_FOR_SERVER":
            kb.append([B(f"Assign {u.telegram_id} {p.platform}", f"adm:asg:{p.id}"), B("Cancel", f"adm:relr:{p.id}")])
        else:
            kb.append([B(f"Release slot of {u.telegram_id}", f"adm:relr:{p.id}")])
    return "PENDING CONNECTIONS\n\n" + ("\n".join(lines) or "none"), kb + [back(ADM)]


def assign_pick_server(s: Session, pid: str) -> Screen:
    kb = []
    for v in s.scalars(select(VpsServer).where(VpsServer.approval_status == "APPROVED")):
        u = vps.server_usage(s, v)
        if u["available"] > 0:
            kb.append([B(f"{v.name} ({u['available']} free)", f"adm:asgto:{pid}:{v.id}")])
    return ("Assign to which server?" if kb else "No server with free capacity."), kb + [back("adm:pend")]


def assign_do(s: Session, admin_id: int, pid: str, sid: str) -> Screen:
    ok, msg = vps.admin_assign_pending(s, pid, sid, admin_id)
    return msg, rows(back("adm:pend"))


# ------------------------------------------------------------------ users / subscriptions
def users_list(s: Session) -> Screen:
    us = list(s.scalars(select(User).order_by(User.created_at.desc()).limit(10)))
    lines = []
    for u in us:
        ok, sub = subs.entitlement(s, u.id)
        lines.append(f"{u.telegram_id} @{u.username or '-'} · {'SUB until ' + format(sub.expiry_date, '%Y-%m-%d') if ok else 'no subscription'}")
    kb = [[B(f"{u.telegram_id}", f"adm:usr:{u.telegram_id}")] for u in us]
    kb.append([B("🔎 Find by Telegram ID", "adm:usrf")])
    return "LATEST USERS\n\n" + ("\n".join(lines) or "none"), kb + [back(ADM)]


def user_detail(s: Session, tid: int) -> Screen:
    u = s.scalar(select(User).where(User.telegram_id == tid))
    if u is None:
        return "User not found.", rows(back("adm:users"))
    ok, sub = subs.entitlement(s, u.id)
    last = subs.latest(s, u.id)
    n = s.scalar(select(func.count()).select_from(TradingAccount).where(TradingAccount.user_id == u.id, TradingAccount.status != "REVOKED")) or 0
    text = (f"USER {u.telegram_id} (@{u.username or '-'})\nJoined: {u.created_at:%Y-%m-%d}\nTerms accepted: {u.tos_accepted_at is not None}\n"
            f"Accounts: {n}\nSubscription: {last.status + ' until ' + format(last.expiry_date, '%Y-%m-%d %H:%M') if last else 'none'}\nBanned: {u.is_banned}")
    t = str(tid)
    kb = [[B("Activate/extend 7d", f"adm:sub:{t}:e7"), B("30d", f"adm:sub:{t}:e30"), B("90d", f"adm:sub:{t}:e90")],
          [B("Suspend", f"adm:sub:{t}:sus"), B("Reactivate", f"adm:sub:{t}:rea")], [B("History", f"adm:sub:{t}:his")],
          [B("Unban" if u.is_banned else "Ban", f"adm:sub:{t}:ban")], back("adm:users")]
    return text, kb


def user_sub_action(s: Session, admin_id: int, tid: int, action: str) -> Screen:
    u = s.scalar(select(User).where(User.telegram_id == tid))
    if u is None:
        return "User not found.", rows(back("adm:users"))
    if action.startswith("e"):
        days = int(action[1:])
        sub = subs.activate(s, u, days, admin_id) if not subs.latest(s, u.id) else subs.extend(s, u, days, admin_id)
        audit(s, admin_id, "subscription_extend", str(tid), {"days": days})
        from app.notifications.service import notify
        notify(s, tid, f"Your subscription is active until {sub.expiry_date:%Y-%m-%d %H:%M} UTC.")
    elif action == "sus":
        audit(s, admin_id, "subscription_suspend", str(tid))
        subs.suspend(s, u, admin_id)
    elif action == "rea":
        audit(s, admin_id, "subscription_reactivate", str(tid))
        subs.reactivate(s, u, admin_id)
    elif action == "ban":
        u.is_banned = not u.is_banned
        audit(s, admin_id, "ban_toggle", str(tid), {"banned": u.is_banned})
    elif action == "his":
        h = subs.history(s, u.id)
        lines = [f"{x.at:%Y-%m-%d %H:%M} {x.action} → {x.new_expiry:%Y-%m-%d}" if x.new_expiry else f"{x.at:%Y-%m-%d} {x.action}" for x in h]
        return "SUBSCRIPTION HISTORY\n\n" + ("\n".join(lines) or "none"), rows(back(f"adm:usr:{tid}"))
    return user_detail(s, tid)


def requests_list(s: Session) -> Screen:
    reqs = subreq.pending_requests(s)
    if not reqs:
        return "SUBSCRIPTION REQUESTS\n\nNo requests are waiting.", rows(back(ADM))
    lines, kb = [], []
    for r in reqs:
        u = s.get(User, r.user_id)
        lines.append(f"{u.telegram_id} @{u.username or '-'} · {r.plan_label} · {r.created_at:%m-%d %H:%M}")
        kb.append([B(f"✅ {u.telegram_id} {r.plan_label}", f"adm:rqa:{r.id}"), B("❌ Reject", f"adm:rqr:{r.id}")])
    return "SUBSCRIPTION REQUESTS\n\n" + "\n".join(lines), kb + [back(ADM)]


def request_decision(s: Session, admin_id: int, req_id: str, approve: bool) -> Screen:
    ok, msg = subreq.decide(s, admin_id, req_id, approve)
    text, kb = requests_list(s)
    return f"{'✅' if ok else '⚠'} {msg}\n\n{text}", kb


def accounts_overview(s: Session) -> Screen:
    by = dict(s.execute(select(TradingAccount.status, func.count()).group_by(TradingAccount.status)).all())
    recent = list(s.scalars(select(TradingAccount).where(TradingAccount.status != "REVOKED").order_by(TradingAccount.created_at.desc()).limit(10)))
    lines = [f"{a.platform} {a.login_masked} · {a.status} · trading {a.trading_status}" for a in recent]
    # credentials are never shown to administrators
    return "ACCOUNTS\n\n" + ", ".join(f"{k}: {v}" for k, v in by.items()) + "\n\n" + "\n".join(lines), rows(back(ADM))


# ------------------------------------------------------------------ strategies
NEXT_STATUS = {"DRAFT": "TESTING", "TESTING": "ACTIVE", "ACTIVE": "DISABLED", "DISABLED": "TESTING"}
NEXT_BT = {"NOT_RUN": "PASSED", "PASSED": "FAILED", "FAILED": "NOT_RUN"}


def strategies_list(s: Session) -> Screen:
    kb, lines = [], []
    for row in s.scalars(select(Strategy).order_by(Strategy.id)):
        st = STRATEGIES.get(row.id)
        pend = (st.spec.get("owner_spec_items_pending") if st else None) or []
        lines.append(f"{row.name} v{row.current_version}: {row.status} · backtest {row.backtest_status}" + (f" · {len(pend)} spec items undefined" if pend else ""))
        kb.append([B(f"{row.name[:16]}: {row.status}→", f"adm:stst:{row.id}"), B(f"BT {row.backtest_status}→", f"adm:stbt:{row.id}")])
    return ("STRATEGIES\n\nLive trading requires status ACTIVE and backtest PASSED. Strategies with undefined owner specification "
            "cannot be set ACTIVE.\n\n" + "\n".join(lines)), kb + [back(ADM)]


def strategy_cycle(s: Session, admin_id: int, sid: str, what: str) -> Screen:
    row = s.get(Strategy, sid)
    if row is None:
        return "Not found", rows(back("adm:strats"))
    if what == "st":
        new = NEXT_STATUS[row.status]
        st = STRATEGIES.get(sid)
        if new == "ACTIVE" and st and st.spec.get("owner_spec_items_pending"):
            return "Cannot activate: the strategy specification is incomplete (DRAFT). Complete it first (docs/STRATEGY_CONFIGURATION.md).", rows(back("adm:strats"))
        row.status = new
    else:
        row.backtest_status = NEXT_BT[row.backtest_status]
    audit(s, admin_id, f"strategy_{what}", sid, {"status": row.status, "backtest": row.backtest_status})
    return strategies_list(s)


# ------------------------------------------------------------------ trading status, health, alerts, policy
def trading_status(s: Session) -> Screen:
    h = get_setting(s, "trading_halt")
    text = f"TRADING STATUS\n\nMode: {get_settings().trading_mode.upper()}\nEmergency suspension: {'ACTIVE since ' + str(h['at']) + ' — ' + str(h['reason']) if h['active'] else 'off'}"
    kb = [[B("▶ Resume trading", "adm:resume")] if h["active"] else [B("🛑 EMERGENCY SUSPEND ALL NEW TRADING", "adm:haltq")], back(ADM)]
    return text + "\n\nSuspension blocks all NEW entries platform-wide. It does not close positions.", kb


def halt(s: Session, admin_id: int, on: bool) -> Screen:
    set_setting(s, "trading_halt", {"active": on, "reason": "admin action" if on else None, "at": str(utcnow()) if on else None})
    audit(s, admin_id, "emergency_halt" if on else "resume_trading")
    return trading_status(s)


def health(s: Session, loops: dict[str, Any], db_ok: str) -> Screen:
    jobs = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    cmds = dict(s.execute(select(TradeCommand.status, func.count()).where(TradeCommand.created_at > utcnow() - timedelta(hours=24)).group_by(TradeCommand.status)).all())
    bad = [f"{n}: {d['last_error']}" for n, d in loops.items() if d["errors"] and d["last_error"]][:5]
    text = (f"SYSTEM HEALTH\n\nDatabase integrity: {db_ok}\nJobs: {jobs or 'none'}\nCommands (24h): {cmds or 'none'}\n"
            f"Loops: " + ", ".join(f"{n} ok={d['runs']}" for n, d in loops.items()) + ("\nLoop errors:\n" + "\n".join(bad) if bad else ""))
    for v in s.scalars(select(VpsServer)):
        text += f"\n{v.name}: {v.health_status}, heartbeat {v.last_heartbeat:%H:%M:%S}" if v.last_heartbeat else f"\n{v.name}: no heartbeat"
    return text, rows([B("💾 Backup database now", "adm:backup")], back(ADM))


def alerts(s: Session) -> Screen:
    evs = list(s.scalars(select(SystemEvent).where(SystemEvent.level.in_(("WARN", "ERROR"))).order_by(SystemEvent.ts.desc()).limit(15)))
    return "RECENT ALERTS\n\n" + ("\n".join(f"{e.ts:%m-%d %H:%M} [{e.level}] {e.category}: {e.message}" for e in evs) or "none"), rows(back(ADM))


def policy(s: Session, admin_id: int | None = None, new: str | None = None) -> Screen:
    if new:
        set_setting(s, "expiry_policy", new)
        audit(s, admin_id or 0, "expiry_policy", new)
    cur = get_setting(s, "expiry_policy")
    text = (f"SUBSCRIPTION EXPIRY POLICY\n\nCurrent: {cur}\n\nSTOP_NEW_ONLY: no new trades, open positions still managed by exit rules.\n"
            f"BROKER_SIDE_ONLY: no new trades, positions untouched (broker SL/TP only).\nCLOSE_AFTER_GRACE: positions closed after "
            f"{get_setting(s, 'expiry_grace_hours')}h.")
    kb = [[B(("● " if cur == name else "") + name, f"adm:polset:{c}")] for c, name in (("s", "STOP_NEW_ONLY"), ("b", "BROKER_SIDE_ONLY"), ("c", "CLOSE_AFTER_GRACE"))]
    return text, kb + [back(ADM)]


def route_admin(s: Session, admin_id: int, data: str, loops: Optional[dict] = None, db_ok: str = "unknown") -> Screen:
    if not _guard(admin_id):
        return "Not authorised.", []
    p = data.split(":")
    a = p[1]
    if a == "home":
        return panel(s)
    if a == "srvs":
        return servers_list(s)
    if a == "srv":
        return server_detail(s, p[2])
    if a == "vpsadd":
        return vps_add_prompt(s, admin_id)
    if a == "appr":
        v = s.get(VpsServer, p[2])
        ok, msg = vps.approve_server(s, v, admin_id)
        return (server_detail(s, p[2])[0] + ("" if ok else f"\n\n⚠ {msg}"), server_detail(s, p[2])[1])
    if a in ("psv", "rsm"):
        vps.set_pause(s, s.get(VpsServer, p[2]), a == "psv", admin_id)
        return server_detail(s, p[2])
    if a == "cap":
        return cap_prompt(s, admin_id, p[2])
    if a == "sacc":
        return server_accounts(s, p[2])
    if a == "pend":
        return pending_list(s)
    if a == "asg":
        return assign_pick_server(s, p[2])
    if a == "asgto":
        return assign_do(s, admin_id, p[2], p[3])
    if a == "relr":
        ok, msg = vps.admin_release_pending(s, p[2], admin_id)
        text, kb = pending_list(s)
        return f"{msg}\n\n{text}", kb
    if a == "users":
        return users_list(s)
    if a == "usr":
        return user_detail(s, int(p[2]))
    if a == "usrf":
        set_state(s, admin_id, "adm_usrfind", {})
        return "Send the user's numeric Telegram ID:", rows([B("Cancel", "adm:users")])
    if a == "sub":
        return user_sub_action(s, admin_id, int(p[2]), p[3])
    if a == "accts":
        return accounts_overview(s)
    if a == "reqs":
        return requests_list(s)
    if a in ("rqa", "rqr"):
        return request_decision(s, admin_id, p[2], a == "rqa")
    if a == "strats":
        return strategies_list(s)
    if a in ("stst", "stbt"):
        return strategy_cycle(s, admin_id, p[2], a[2:])
    if a == "trade":
        return trading_status(s)
    if a == "haltq":
        return "Suspend ALL new trading on the platform?", rows([B("Yes, suspend", "adm:halt")], [B("Cancel", "adm:trade")])
    if a == "halt":
        return halt(s, admin_id, True)
    if a == "resume":
        return halt(s, admin_id, False)
    if a == "health":
        return health(s, loops or {}, db_ok)
    if a == "alerts":
        return alerts(s)
    if a == "pol":
        return policy(s)
    if a == "polset":
        return policy(s, admin_id, {"s": "STOP_NEW_ONLY", "b": "BROKER_SIDE_ONLY", "c": "CLOSE_AFTER_GRACE"}[p[2]])
    return panel(s)
