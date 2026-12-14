"""Managed background loops (run by the Supervisor inside the single Web Service process)."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select

from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.settings_store import get_setting
from app.database.models import (AccountSnapshot, SystemEvent, TerminalInstance, TradeCommand, TradingAccount, User)
from app.database.session import run_db, utcnow
from app.execution import service as execution
from app.jobs import queue
from app.jobs.supervisor import Supervisor
from app.monitoring import agent_sync  # noqa: F401  (imported for side-effect free registration)
from app.monitoring.backup import backup_database
from app.monitoring.events import log_event
from app.notifications.service import notify, notify_admin
from app.orchestrator import scheduler
from app.subscriptions import service as subs
from app.telegram.client import TelegramError, get_telegram
from app.vps_manager import service as vps

log = get_logger("loops")
WORKER_ID = f"web-{uuid.uuid4().hex[:8]}"


# ------------------------------------------------------------------------- job handlers
async def _handle_send_message(payload: dict[str, Any]) -> None:
    try:
        await get_telegram().send_message(payload["chat_id"], payload["text"], payload.get("buttons"))
    except TelegramError as exc:
        if exc.code in (400, 403):      # user blocked the bot / chat not found: do not retry forever
            log.warning("message not deliverable (%s)", exc.code)
            return
        raise


HANDLERS = {"send_message": _handle_send_message}


async def job_worker_loop() -> None:
    for _ in range(25):     # drain a bounded batch per tick
        job = await run_db(queue.claim_next, WORKER_ID, 60)
        if job is None:
            return
        handler = HANDLERS.get(job["kind"])
        try:
            if handler is None:
                raise RuntimeError(f"no handler for job kind {job['kind']}")
            await handler(job["payload"])
            await run_db(queue.complete, job["id"])
        except Exception as exc:  # noqa: BLE001
            log.warning("job %s failed: %s", job["kind"], type(exc).__name__)
            await run_db(queue.fail, job["id"], f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------------------- strategy
async def strategy_loop() -> None:
    snaps = await run_db(scheduler.build_snapshots, write=False)
    if not snaps:
        return
    logs: list = []
    plans = await asyncio.to_thread(scheduler.evaluate_all, snaps, scheduler.default_cache, logs)
    for lvl, acct, msg in logs[:50]:
        log.info("%s %s %s", lvl, acct[:8], msg)
    if plans:
        stats = await run_db(scheduler.apply_plans, plans)
        if stats["opened"] or stats["closed"] or stats["modified"]:
            log.info("strategy cycle: %s", stats)


# ------------------------------------------------------------------------- infrastructure monitor
def _monitor(s) -> None:
    vps.monitor_servers(s)
    vps.expire_reservations(s)
    vps.reconcile_reservations(s)
    execution.expire_commands(s)
    queue.recover_stale(s)
    # terminals stuck CONNECTING (the agent normally reports a precise failure itself; this is only the safety net) after 10 minutes
    cutoff = utcnow() - timedelta(minutes=10)
    for term in s.scalars(select(TerminalInstance).where(TerminalInstance.status == "CONNECTING",
                                                         TerminalInstance.connect_requested_at < cutoff)):
        acct = s.get(TradingAccount, term.account_id) if term.account_id else None
        if acct is not None and acct.status == "CONNECTING":
            from app.monitoring.agent_sync import _auth_failed
            _auth_failed(s, term, acct, "connection timeout")
    vps.check_capacity_alerts(s)


async def monitor_loop() -> None:
    await run_db(_monitor)


async def pending_loop() -> None:
    n = await run_db(vps.process_pending)
    if n:
        log.info("assigned %d pending connections", n)


# ------------------------------------------------------------------------- subscriptions
def _subscription_tick(s) -> None:
    expired = subs.expire_due(s)
    for sub in expired:
        user = s.get(User, sub.user_id)
        policy = get_setting(s, "expiry_policy", "STOP_NEW_ONLY")
        text = {"STOP_NEW_ONLY": "Your subscription has expired. No new trades will be opened. Existing positions keep "
                                 "their Stop Loss/Take Profit and exit rules.",
                "BROKER_SIDE_ONLY": "Your subscription has expired. No new trades will be opened and positions are no "
                                    "longer managed; broker-side Stop Loss/Take Profit remain active.",
                "CLOSE_AFTER_GRACE": f"Your subscription has expired. No new trades will be opened and remaining "
                                     f"positions will be closed after {get_setting(s, 'expiry_grace_hours', 24)} hours "
                                     f"unless you renew."}.get(policy, "Your subscription has expired.")
        notify(s, user.telegram_id, "SUBSCRIPTION EXPIRED\n\n" + text)
        log_event(s, "subscription", f"Subscription expired for user {user.telegram_id}")
    if get_setting(s, "expiry_policy") == "CLOSE_AFTER_GRACE":
        grace = timedelta(hours=float(get_setting(s, "expiry_grace_hours", 24)))
        for user in s.scalars(select(User)):
            ok, _ = subs.entitlement(s, user.id)
            last = subs.latest(s, user.id)
            if ok or last is None or last.status != "EXPIRED" or utcnow() - last.expiry_date < grace:
                continue
            for acct in s.scalars(select(TradingAccount).where(TradingAccount.user_id == user.id, TradingAccount.status == "ACTIVE")):
                n = execution.close_all(s, acct, "SYSTEM", f"expiry{last.expiry_date:%Y%m%d}")
                if n:
                    notify(s, user.telegram_id, f"Grace period ended: closing {n} open position(s) on {acct.login_masked}.",
                           dedupe_key=f"expiry-close:{acct.id}:{last.expiry_date:%Y%m%d}")


async def subscription_loop() -> None:
    await run_db(_subscription_tick)


# ------------------------------------------------------------------------- housekeeping & backup
def _housekeeping(s) -> None:
    now = utcnow()
    s.execute(delete(AccountSnapshot).where(AccountSnapshot.ts < now - timedelta(days=30)))
    s.execute(delete(SystemEvent).where(SystemEvent.ts < now - timedelta(days=60)))
    s.execute(delete(TradeCommand).where(TradeCommand.status.in_(("EXECUTED", "FAILED", "EXPIRED", "CANCELLED")),
                                         TradeCommand.completed_at < now - timedelta(days=45)))
    queue.purge_finished(s, 7)


async def housekeeping_loop() -> None:
    await run_db(_housekeeping)


_last_backup = {"at": None}


async def backup_loop() -> None:
    st = get_settings()
    last = _last_backup["at"]
    if last is not None and (utcnow() - last) < timedelta(hours=st.backup_interval_hours):
        return
    path = await asyncio.to_thread(backup_database, st.db_path, st.backups_path, st.backup_retention)
    _last_backup["at"] = utcnow()
    log.info("database backup written: %s", os.path.basename(path))


# ------------------------------------------------------------------------- telegram long polling fallback
async def polling_loop(dispatch) -> None:
    offset = 0
    tg = get_telegram()
    while True:
        updates = await tg.get_updates(offset, timeout=25)
        for u in updates:
            offset = max(offset, u["update_id"] + 1)
            await dispatch(u)
        if not updates:
            await asyncio.sleep(0.2)


async def webhook_loop() -> None:
    """(Re-)register the Telegram webhook; retried every 10 minutes so a temporary outage at boot cannot leave the bot deaf."""
    from app.telegram.client import derive_webhook_secret
    st = get_settings()
    await get_telegram().set_webhook(f"{st.base_url}/telegram/webhook", derive_webhook_secret())


async def commands_loop() -> None:
    """Keep the Telegram "/" menu current: user commands for everyone, plus admin commands only for the administrator."""
    from app.bot.dispatcher import ADMIN_COMMAND_LIST, USER_COMMAND_LIST
    tg = get_telegram()
    await tg.set_commands(USER_COMMAND_LIST)
    admin = get_settings().admin_telegram_id
    if admin:
        await tg.set_commands(USER_COMMAND_LIST + ADMIN_COMMAND_LIST, chat_id=admin)


def build_supervisor() -> Supervisor:
    st = get_settings()
    sup = Supervisor()
    sup.add("jobs", job_worker_loop, 1.0)
    sup.add("strategy", strategy_loop, float(st.strategy_interval_seconds))
    sup.add("monitor", monitor_loop, 15.0)
    sup.add("pending", pending_loop, 20.0)
    sup.add("subscriptions", subscription_loop, 60.0)
    sup.add("housekeeping", housekeeping_loop, 3600.0)
    sup.add("backup", backup_loop, 600.0)
    if st.telegram_bot_token:
        sup.add("commands", commands_loop, 3600.0)
    if st.base_url and st.telegram_bot_token:
        sup.add("webhook", webhook_loop, 600.0)
    return sup
