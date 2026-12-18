"""Processes the periodic authenticated sync from a VPS agent: heartbeat, terminal state, positions,
history, symbols, market data and command results. The broker's reported state is the source of truth."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import delete, select

from app.accounts import service as accounts
from app.analysis.market_cache import MarketCache, cache as default_cache
from app.brokers.symbols import canonicalize
from app.core.logging import get_logger
from app.database.models import (AccountInstrument, AccountSnapshot, Broker, OpenPosition, RiskConfig, TerminalInstance,
                                 TradeCommand, TradeHistory, TradingAccount, User, UserStrategyConfig, VpsServer)
from app.database.session import utcnow
from app.execution import service as execution
from app.monitoring.events import log_event
from app.notifications.service import notify, notify_admin
from app.strategies.registry import STRATEGIES
from app.strategies.selector import AUTO_ID
from app.vps_manager import service as vps
from sqlalchemy.orm import Session

log = get_logger("agent_sync")
SNAPSHOT_EVERY = timedelta(seconds=60)
SYMBOL_REFRESH = timedelta(hours=12)


def _dt(epoch) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OSError):
        return None


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def process_sync(s: Session, server: VpsServer, payload: dict[str, Any], mcache: MarketCache = default_cache) -> dict[str, Any]:
    now = utcnow()
    res = payload.get("resources") or {}
    was_offline = server.health_status == "OFFLINE"
    server.last_heartbeat = now
    server.health_status = "ONLINE"
    server.offline_alert_sent = False
    server.agent_version = str(payload.get("agent_version", server.agent_version or ""))[:32]
    if payload.get("host"):
        server.host = str(payload["host"])[:64]
    server.resources = {**(server.resources or {}), **{k: res[k] for k in ("cpu_pct", "ram_pct", "disk_pct", "templates") if k in res}}
    for src, dst in (("cpu_cores", "cpu_cores"), ("ram_mb", "ram_mb"), ("storage_gb", "storage_gb")):
        if res.get(src):
            setattr(server, dst, int(res[src]))
    if was_offline:
        log_event(s, "vps", f"Server {server.name} back ONLINE", server_id=server.id)
        notify_admin(s, f"VPS ONLINE\n\nServer {server.name} is reporting again. Terminals are re-verified before "
                        f"accounts resume.")

    for rep in payload.get("terminals") or []:
        _process_terminal(s, server, rep, mcache, now)
    for result in payload.get("results") or []:
        execution.handle_result(s, result, server.id)

    vps.process_pending(s)
    return build_response(s, server)


# ----------------------------------------------------------------------------------- terminals
def _process_terminal(s: Session, server: VpsServer, rep: dict, mcache: MarketCache, now: datetime) -> None:
    term = s.get(TerminalInstance, str(rep.get("terminal_id", "")))
    if term is None or term.server_id != server.id:
        log_event(s, "security", "Agent reported a terminal that does not belong to it", level="WARN", server_id=server.id)
        return
    status = str(rep.get("status", ""))
    acct = s.get(TradingAccount, term.account_id) if term.account_id else None
    term.last_status_at = now

    if term.status == "RESERVED":
        return      # a reserved slot has no terminal yet: nothing an agent reports may release or alter it
    if status == "STOPPED":
        # Only a terminal we explicitly asked to stop (disconnect) is released by a STOPPED report.
        if term.status == "STOPPING":
            vps.release_terminal(s, term, "terminal stopped and wiped", "RELEASED")
            vps.process_pending(s)
        return
    if acct is None or acct.status == "REVOKED":
        return
    if status == "AUTH_FAILED":
        _auth_failed(s, term, acct, str(rep.get("error", "")), str(rep.get("error_class") or "no_result"), rep.get("diag") or {},
                     diag_path=str(rep.get("diag_path") or ""), attempts=rep.get("attempts") or [])
        return
    if status == "ERROR":
        err = str(rep.get("error", ""))[:255]
        if err != term.last_error:
            log.warning("terminal %s ERROR server=%s detail=%s", term.id[:8], acct.server_name, err)
        term.last_error = err
        return
    if status == "DISCONNECTED":
        if term.status == "ACTIVE":
            log.warning("terminal %s DISCONNECTED from broker server=%s", term.id[:8], acct.server_name)
            term.status, acct.status = "DISCONNECTED", "DISCONNECTED"
            user = s.get(User, acct.user_id)
            notify(s, user.telegram_id, f"CONNECTION LOST\n\nYour terminal for account {acct.login_masked} lost its broker "
                                        f"connection. New orders are paused; existing Stop Loss/Take Profit stay active at "
                                        f"the broker. We are reconnecting.")
            log_event(s, "account", "Terminal disconnected from broker", level="WARN", account_id=acct.id)
        return
    if status != "ACTIVE":
        return

    # ---- ACTIVE
    previous = term.status
    if term.desired_state != "RUNNING":
        return
    ea = rep.get("ea") or {}
    if _requires_handshake(server) and not ea.get("ok"):
        # Agents >= 1.1.0 prove the Expert Advisor is attached, the right version and watching the right folder BEFORE saying ACTIVE.
        log.warning("terminal %s reported ACTIVE without a verified EA handshake; account stays %s", term.id[:8], previous)
        return
    term.status = "ACTIVE"
    acct.status = "ACTIVE"
    info = rep.get("account") or {}
    _update_account(s, acct, info, now)
    if rep.get("positions") is not None:
        _reconcile_positions(s, acct, rep["positions"], now)
    if rep.get("history"):
        _upsert_history(s, acct, rep["history"])
    if rep.get("symbols"):
        _upsert_symbols(s, acct, rep["symbols"], now)
    for key, rows in (rep.get("rates") or {}).items():
        sym, _, tf = key.rpartition("|")
        mcache.update_rates(acct.id, sym, tf, rows)
    for sym, t in (rep.get("ticks") or {}).items():
        mcache.update_tick(acct.id, sym, _f(t.get("bid")), _f(t.get("ask")))

    user = s.get(User, acct.user_id)
    actual = str(info.get("server") or "").strip()
    if actual:
        if actual.lower() != (acct.server_name or "").strip().lower():
            log.warning("SERVER MISMATCH terminal=%s requested=%s actual=%s", term.id[:8], acct.server_name, actual)
            log_event(s, "account", f"Terminal connected to '{actual}' but '{acct.server_name}' was requested", level="WARN", account_id=acct.id)
            notify_admin(s, f"SERVER MISMATCH\n\nAccount {acct.login_masked}: requested server '{acct.server_name}', terminal is on '{actual}'.",
                         dedupe_key=f"srvmismatch:{acct.id}")
        elif previous != "ACTIVE":
            log.info("terminal %s authorised on requested server %s", term.id[:8], actual)
    if previous != "ACTIVE":
        log.info("terminal %s %s -> ACTIVE account=%s server=%s demo=%s | EA handshake: version=%s chart=%s attempt=%s answered_after=%ss data_path=%s",
                 term.id[:8], previous, acct.login_masked, acct.server_name, acct.is_demo, ea.get("version"), ea.get("chart_symbol"),
                 ea.get("attempt"), ea.get("answered_after_s"), ea.get("data_path"))
        if ea and ea.get("bridge_transport") == "slots":
            log.warning("terminal %s: bridge is using the SLOT transport (MetaTrader directory enumeration is failing on this VPS)", term.id[:8])
        if ea and ea.get("trade_allowed") is False:
            log.warning("terminal %s: Algo Trading is DISABLED in the terminal; orders would be rejected until it is enabled", term.id[:8])
            notify_admin(s, f"ALGO TRADING DISABLED\n\nTerminal for {acct.login_masked} is connected but Algo Trading is off in MetaTrader; orders will be rejected.",
                         dedupe_key=f"algooff:{acct.id}")
    if previous == "CONNECTING":
        broker = s.get(Broker, acct.broker_id)
        notify(s, user.telegram_id,
               f"ACCOUNT CONNECTED SUCCESSFULLY\n\nPlatform: {acct.platform}\nBroker: {broker.name}\n"
               f"Account: {acct.login_masked}\nBalance: {_money(acct.balance, acct.currency)}\n"
               f"Equity: {_money(acct.equity, acct.currency)}\nType: {'Demo' if acct.is_demo else 'Real'}\n"
               f"Connection: Active\n\nTrading status: OFF",
               [[{"text": "START TRADING", "callback_data": f"tr:start:{acct.id}"}],
                [{"text": "CONFIGURE STRATEGY", "callback_data": f"ins:menu:{acct.id}"}],
                [{"text": "ACCOUNT DASHBOARD", "callback_data": f"acc:open:{acct.id}"}]])
        log_event(s, "account", "Account connected and verified", account_id=acct.id, server_id=server.id)
    elif previous in ("DISCONNECTED", "UNAVAILABLE"):
        notify(s, user.telegram_id, f"CONNECTION RESTORED\n\nAccount {acct.login_masked} is connected again. "
                                    f"Positions were reconciled with your broker.")
        log_event(s, "account", f"Terminal recovered from {previous}", account_id=acct.id)


def _requires_handshake(server: VpsServer) -> bool:
    nums = [int(x) for x in re.findall(r"\d+", server.agent_version or "")[:3]] or [0]
    return tuple(nums) >= (1, 1, 0)


def _money(v: Optional[float], ccy: Optional[str]) -> str:
    return "n/a" if v is None else f"{v:,.2f} {ccy or ''}".strip()


_INFRA = ("A technical fault on our trading server (not your login) prevented the connection: {what}. "
          "The administrator has been notified with diagnostics.")
_FAIL_TEXT = {
    "invalid_credentials": ("The broker refused the login on server {server}. Please check the account number, that you used the MT4/MT5 "
                            "TRADING password (not your main/Personal Area password), and that this is the server shown for THIS account."),
    "account_blocked": "The broker reports this account as disabled, blocked or expired on server {server}.",
    "server_unreachable": ("Our terminal could not reach broker server {server}. This usually means the server name is not in our terminal's "
                           "server list (for example demo/trial servers) rather than a wrong password. The administrator has been notified."),
    "no_result": ("Our terminal gave no login result for server {server} within the time limit. The administrator has been notified "
                  "with diagnostics."),
    "ea_not_attached": _INFRA.replace("{what}", "our execution component did not start in the terminal"),
    "ea_bridge_silent": _INFRA.replace("{what}", "our execution component started but could not communicate"),
    "ea_path_mismatch": _INFRA.replace("{what}", "our execution component is using the wrong data folder"),
    "ea_not_portable": _INFRA.replace("{what}", "the trading terminal is not running in its isolated folder"),
    "ea_bridge_request_failed": _INFRA.replace("{what}", "our execution component could not read its requests"),
    "ea_version_mismatch": _INFRA.replace("{what}", "our execution component is out of date"),
    "terminal_exited": _INFRA.replace("{what}", "the trading terminal keeps closing"),
    "template_missing": _INFRA.replace("{what}", "no terminal is installed for this broker/platform"),
    "wiped_before_success": _INFRA.replace("{what}", "the terminal was stopped before it finished starting"),
}
_ADMIN_HINT = {
    "ea_not_attached": "The terminal started but the Expert Advisor never attached to a chart. Open the diagnostics bundle: mql_logs/ shows whether the EA loaded; "
                       "terminal_journal/ shows login/symbol problems; report.json shows the process session (session 0 = no desktop) and the chart symbols tried.",
    "ea_bridge_silent": "The EA runs (status.txt updates) but does not answer even the fixed-name probe: it is not reading the folder the agent writes to. Compare report.json bridge paths with "
                        "the EA's files_path in bridge/status.txt and read bridge/ea_log.txt.",
    "ea_path_mismatch": "The EA writes to a different MetaTrader data folder than the agent watches (terminal not running in portable mode?).",
    "ea_not_portable": "MetaTrader ignored /portable: its data folder is under %APPDATA%\\MetaQuotes\\Terminal\\<hash>. See report.json stray_data_folders and bridge/status.txt (portable=0).",
    "ea_bridge_request_failed": "The EA is alive and answers the fixed-name probe but cannot discover/open request files. report.json evidence.bridge_selftest.probe has find_err, found_count, "
                                "open_fail_total, last_open_err and the in-folder listing; bridge/ea_log.txt shows every attempt with error codes.",
    "ea_version_mismatch": "Re-run scripts\\prepare_terminal_template.ps1 so the template contains the newly compiled EA.",
    "terminal_exited": "Check exit code in report.json and the terminal journal in the bundle.",
    "template_missing": "Run scripts\\prepare_terminal_template.ps1 for this platform/broker.",
    "server_unreachable": "If the server is a demo/trial server missing from the VPS terminal, refresh its server list (docs/TROUBLESHOOTING.md).",
    "no_result": "If the server is a demo/trial server missing from the VPS terminal, refresh its server list (docs/TROUBLESHOOTING.md).",
}


def _auth_failed(s: Session, term: TerminalInstance, acct: TradingAccount, error: str, error_class: str = "no_result",
                 diag: Optional[dict] = None, diag_path: str = "", attempts: Optional[list] = None) -> None:
    user = s.get(User, acct.user_id)
    server = acct.server_name or "?"
    lines = [str(x)[:240] for x in (diag or {}).get("lines", [])][-12:]       # the NEWEST evidence (bridge log, self-test verdict) matters most
    tried = [f"attempt {a.get('attempt')}: chart={a.get('chart_symbol')} -> {a.get('outcome')}" for a in (attempts or [])][:6]
    log.warning("LOGIN FAILED terminal=%s platform=%s account=%s requested_server=%s class=%s detail=%s attempts=%s journal=%s bundle=%s",
                term.id[:8], acct.platform, acct.login_masked, server, error_class, error[:120], tried, " | ".join(lines), diag_path)
    accounts.disconnect_account(s, acct, reason="authentication failed")
    acct.status = "REVOKED"
    term.desired_state = "STOPPED"
    term.last_error = f"{error_class}: {error}"[:255]
    notify(s, user.telegram_id,
           "ACCOUNT CONNECTION FAILED\n\n" + _FAIL_TEXT.get(error_class, _FAIL_TEXT["no_result"]).format(server=server) +
           "\n\nYour saved credentials were deleted.", [[{"text": "Try again", "callback_data": "lnk:new"}]])
    notify_admin(s, f"LOGIN FAILED (diagnostics)\n\nPlatform: {acct.platform}\nAccount: {acct.login_masked}\nServer requested: {server}\n"
                    f"Cause: {error_class}\nDetail: {error[:500]}\n" + ("Attempts:\n" + "\n".join(tried) + "\n" if tried else "") +
                    (f"VPS diagnostics bundle (no credentials): {diag_path}\n" if diag_path else "") +
                    "Evidence:\n" + ("\n".join(lines) or "(none captured)") +
                    (f"\n\n{_ADMIN_HINT[error_class]}" if error_class in _ADMIN_HINT else ""),
                 dedupe_key=f"authfail:{term.id}")
    log_event(s, "account", f"Login failed ({error_class}) on {server}", level="WARN", account_id=acct.id, data={"journal": lines, "attempts": tried, "bundle": diag_path})


def _update_account(s: Session, acct: TradingAccount, info: dict, now: datetime) -> None:
    if not info:
        return
    acct.balance, acct.equity = _f(info.get("balance")), _f(info.get("equity"))
    acct.margin, acct.margin_free = _f(info.get("margin")), _f(info.get("free_margin"))
    acct.currency = info.get("currency") or acct.currency
    acct.leverage = int(info["leverage"]) if info.get("leverage") else acct.leverage
    if info.get("is_demo") is not None:
        acct.is_demo = bool(info["is_demo"])
    mm = str(info.get("margin_mode", "")).upper()
    if mm in ("HEDGING", "NETTING"):
        acct.margin_mode = mm
    elif acct.platform == "MT4":
        acct.margin_mode = "HEDGING"
    acct.last_account_update = now
    risk = s.scalar(select(RiskConfig).where(RiskConfig.account_id == acct.id))
    if risk is not None and acct.equity:
        today = now.strftime("%Y-%m-%d")
        if risk.day_start_date != today:
            risk.day_start_date, risk.day_start_equity = today, acct.equity
        risk.peak_equity = max(risk.peak_equity or 0.0, acct.equity)
    last = s.scalar(select(AccountSnapshot.ts).where(AccountSnapshot.account_id == acct.id).order_by(AccountSnapshot.ts.desc()).limit(1))
    if (last is None or now - last >= SNAPSHOT_EVERY) and acct.equity is not None:
        s.add(AccountSnapshot(account_id=acct.id, balance=acct.balance or 0, equity=acct.equity,
                              margin=acct.margin, free_margin=acct.margin_free))


def _strategy_for_comment(s: Session, comment: Optional[str], cache: dict) -> Optional[str]:
    if not comment:
        return None
    if comment not in cache:
        cmd = s.scalar(select(TradeCommand).where(TradeCommand.id.like(f"{comment[:8]}%"), TradeCommand.kind == "OPEN"))
        cache[comment] = cmd.strategy_id if cmd else None
    return cache[comment]


def _reconcile_positions(s: Session, acct: TradingAccount, positions: list[dict], now: datetime) -> None:
    attr: dict = {}
    existing = {p.ticket: p for p in s.scalars(select(OpenPosition).where(OpenPosition.account_id == acct.id))}
    seen = set()
    for p in positions:
        ticket = str(p.get("ticket"))
        seen.add(ticket)
        row = existing.get(ticket)
        if row is None:
            row = OpenPosition(account_id=acct.id, ticket=ticket, symbol=str(p.get("symbol")), direction=str(p.get("direction")),
                               volume=_f(p.get("volume")), open_price=_f(p.get("open_price")))
            s.add(row)
        row.volume, row.open_price = _f(p.get("volume")), _f(p.get("open_price"))
        row.sl, row.tp = _f(p.get("sl")) or None, _f(p.get("tp")) or None
        row.profit, row.swap, row.commission = _f(p.get("profit")), _f(p.get("swap")), _f(p.get("commission"))
        row.open_time = _dt(p.get("open_time")) or row.open_time
        row.magic, row.comment = p.get("magic"), (p.get("comment") or "")[:64]
        row.strategy_id = row.strategy_id or (_strategy_for_comment(s, row.comment, attr) if p.get("magic") == acct.magic_number else None)
        row.last_seen_at = now
    gone = [t for t in existing if t not in seen]
    if gone:
        s.execute(delete(OpenPosition).where(OpenPosition.account_id == acct.id, OpenPosition.ticket.in_(gone)))
    # Protective-stop audit: any position opened by us must carry a Stop Loss.
    for p in positions:
        if p.get("magic") == acct.magic_number and not _f(p.get("sl")):
            cmd = s.scalar(select(TradeCommand).where(TradeCommand.id.like(f"{(p.get('comment') or 'x')[:8]}%"),
                                                      TradeCommand.kind == "OPEN"))
            if cmd is not None and cmd.sl:
                term = s.get(TerminalInstance, acct.terminal_id)
                if term is not None:
                    execution._add_command(s, acct, term, f"fixsl:{cmd.id}", "MODIFY", symbol=cmd.symbol,
                                           ticket=str(p["ticket"]), sl=cmd.sl, tp=cmd.tp, source="SYSTEM", ttl=300)


def _upsert_history(s: Session, acct: TradingAccount, rows: list[dict]) -> None:
    have = set(s.scalars(select(TradeHistory.ticket).where(TradeHistory.account_id == acct.id,
                                                           TradeHistory.ticket.in_([str(r.get("ticket")) for r in rows]))))
    attr: dict = {}
    for r in rows:
        t = str(r.get("ticket"))
        if t in have:
            continue
        s.add(TradeHistory(account_id=acct.id, ticket=t, symbol=str(r.get("symbol")), direction=str(r.get("direction")),
                           volume=_f(r.get("volume")), open_price=_f(r.get("open_price")), close_price=_f(r.get("close_price")),
                           open_time=_dt(r.get("open_time")), close_time=_dt(r.get("close_time")), profit=_f(r.get("profit")),
                           swap=_f(r.get("swap")), commission=_f(r.get("commission")),
                           strategy_id=_strategy_for_comment(s, r.get("comment"), attr) if r.get("magic") == acct.magic_number else None,
                           comment=(r.get("comment") or "")[:64]))
        have.add(t)


def _upsert_symbols(s: Session, acct: TradingAccount, symbols: list[dict], now: datetime) -> None:
    existing = {r.broker_symbol: r for r in s.scalars(select(AccountInstrument).where(AccountInstrument.account_id == acct.id))}
    for d in symbols[:2000]:
        name = str(d.get("name", ""))[:48]
        if not name:
            continue
        canon, cat = canonicalize(name)
        spec = {"digits": d.get("digits"), "point": d.get("point"), "tick_size": d.get("tick_size"),
                "tick_value": d.get("tick_value"), "contract_size": d.get("contract_size"), "min_lot": d.get("min_lot"),
                "max_lot": d.get("max_lot"), "lot_step": d.get("lot_step"), "stops_level_points": d.get("stops_level"),
                "margin_per_lot": d.get("margin_per_lot"), "trade_allowed": bool(d.get("trade_allowed", True))}
        row = existing.get(name)
        if row is None:
            s.add(AccountInstrument(account_id=acct.id, broker_symbol=name, canonical_symbol=canon[:48], category=cat,
                                    spec=spec, last_synced_at=now))
        else:
            row.spec, row.last_synced_at, row.canonical_symbol, row.category = spec, now, canon[:48], cat


# ----------------------------------------------------------------------------------- response
def build_response(s: Session, server: VpsServer) -> dict[str, Any]:
    terminals_out, subs = [], {}
    for term in s.scalars(select(TerminalInstance).where(TerminalInstance.server_id == server.id,
                                                         TerminalInstance.status.notin_(("RELEASED", "FAILED")))):
        broker = s.get(Broker, term.broker_id)
        if term.status == "RESERVED":
            continue        # reservation only: nothing to run, stop or wipe on the VPS
        if term.status == "STOPPING":
            terminals_out.append({"terminal_id": term.id, "action": "stop_wipe", "platform": term.platform})
            continue
        if not term.account_id:
            continue
        acct = s.get(TradingAccount, term.account_id)
        if acct is None or acct.status == "REVOKED":
            continue
        terminals_out.append({"terminal_id": term.id, "action": "run", "platform": term.platform, "slot": term.slot_number,
                              "broker": broker.code, "account_id": acct.id, "magic": acct.magic_number,
                              "need_credentials_if_stopped": True})
        if term.status in ("ACTIVE",):
            subs[term.id] = _subscriptions_for(s, acct)
            subs[term.id]["want_symbols"] = _want_symbols(s, acct)
    return {"server_id": server.id, "approved": server.approval_status == "APPROVED", "terminals": terminals_out,
            "subscriptions": subs, "commands": execution.dispatch_for_server(s, server.id), "server_time": utcnow().isoformat(),
            "poll_seconds": 3}


def _want_symbols(s: Session, acct: TradingAccount) -> bool:
    last = s.scalar(select(AccountInstrument.last_synced_at).where(AccountInstrument.account_id == acct.id)
                    .order_by(AccountInstrument.last_synced_at.desc()).limit(1))
    return last is None or utcnow() - last > SYMBOL_REFRESH


def _subscriptions_for(s: Session, acct: TradingAccount) -> dict:
    wanted: dict[str, set[str]] = {}
    for cfg in s.scalars(select(UserStrategyConfig).where(UserStrategyConfig.account_id == acct.id, UserStrategyConfig.enabled.is_(True))):
        tfs = wanted.setdefault(cfg.broker_symbol, set())
        if cfg.strategy_id == AUTO_ID:
            for st in STRATEGIES.values():
                tfs.update(st.required_timeframes(cfg.timeframe, st.merged_params(cfg.params)))
        elif cfg.strategy_id in STRATEGIES:
            st = STRATEGIES[cfg.strategy_id]
            tfs.update(st.required_timeframes(cfg.timeframe, st.merged_params(cfg.params)))
    for pos in s.scalars(select(OpenPosition.symbol).where(OpenPosition.account_id == acct.id)):
        wanted.setdefault(pos, set())
    return {"symbols": [{"symbol": sym, "timeframes": sorted(tfs), "bars": 300} for sym, tfs in wanted.items()],
            "ticks": sorted(wanted)}
