"""Telegram update dispatcher: routing, credential-safe conversation flows, admin authorisation."""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from typing import Any, Optional

from app.accounts import service as accounts
from app.bot import admin_screens as adm
from app.bot import texts
from app.bot import user_screens as ui
from app.bot.ui import B, Screen, clear_state, get_or_create_user, get_state, rows, set_state
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.security import get_cipher
from app.database.models import User
from app.database.session import integrity_check, run_db
from app.monitoring.backup import backup_database
from app.telegram.client import TelegramError, get_telegram

log = get_logger("bot")
runtime: dict[str, Any] = {"supervisor": None}
_hits: dict[int, deque] = defaultdict(lambda: deque(maxlen=30))

USER_COMMAND_LIST = [("start", "Main menu"), ("menu", "Main menu"), ("subscription", "Subscription / request an upgrade"),
                     ("help", "Help and support"), ("cancel", "Cancel the current step")]
ADMIN_COMMAND_LIST = [("admin", "Admin control panel"), ("requests", "Subscription requests"), ("users", "Users and subscriptions"),
                      ("accounts", "Connected accounts"), ("servers", "VPS servers"), ("pending", "Pending connections"),
                      ("strategies", "Strategies"), ("trading_status", "Emergency suspension"), ("system_health", "System health"),
                      ("alerts", "Recent alerts")]
ADMIN_COMMANDS = {"/admin": "adm:home", "/requests": "adm:reqs", "/users": "adm:users", "/accounts": "adm:accts", "/servers": "adm:srvs",
                  "/pending": "adm:pend", "/strategies": "adm:strats", "/trading_status": "adm:trade",
                  "/system_health": "adm:health", "/alerts": "adm:alerts"}
DEL_WARN = ("\n\n⚠ I could NOT delete your last message. Please delete it yourself now and consider changing your trading "
            "password afterwards.")


def is_admin(tid: int) -> bool:
    return bool(tid) and tid == get_settings().admin_telegram_id


def rate_limited(tid: int) -> bool:
    now = time.monotonic()
    q = _hits[tid]
    q.append(now)
    return len(q) >= 20 and now - q[0] < 10


async def send(chat_id: int, screen: Screen, message_id: Optional[int] = None) -> None:
    tg = get_telegram()
    text, kb = screen
    try:
        if message_id:
            await tg.edit_message(chat_id, message_id, text, kb or None)
            return
    except TelegramError:
        pass
    await tg.send_message(chat_id, text, kb or None)


# ---------------------------------------------------------------------------- sync pieces
def _prepare_user(s, from_: dict) -> tuple[Optional[dict], Optional[str]]:
    u = get_or_create_user(s, from_["id"], from_.get("username"), from_.get("first_name"))
    return {"id": u.id, "banned": u.is_banned, "tos": u.tos_accepted_at is not None}, None


def _callback(s, tid: int, data: str, loops: dict, db_ok: str) -> Screen:
    user = s.query(User).filter_by(telegram_id=tid).one()
    clear_state(s, tid)
    if data.startswith("adm:"):
        if not is_admin(tid):
            return "Not authorised.", []
        return adm.route_admin(s, tid, data, loops, db_ok)
    if user.is_banned:
        return "Your access has been suspended.", []
    if user.tos_accepted_at is None and not data.startswith("tos:"):
        return ui.terms_screen()
    return ui.route_callback(s, user, data)


def _command(s, tid: int, cmd: str, loops: dict, db_ok: str) -> Optional[Screen]:
    user = s.query(User).filter_by(telegram_id=tid).one()
    clear_state(s, tid)
    if cmd in ADMIN_COMMANDS:
        return adm.route_admin(s, tid, ADMIN_COMMANDS[cmd], loops, db_ok) if is_admin(tid) else ("Not authorised.", [])
    if user.is_banned:
        return "Your access has been suspended.", []
    if cmd in ("/start", "/menu"):
        return ui.terms_screen() if user.tos_accepted_at is None else ui.main_menu(s, user)
    if cmd == "/subscription":
        return ui.subscription(s, user)
    if cmd == "/help":
        return texts.HELP, rows([B("Terms & risk disclosure", "tos:show")], [B("Main menu", "menu:main")])
    if cmd == "/cancel":
        return "Cancelled.", rows([B("Main menu", "menu:main")])
    return None


def _text_flow(s, tid: int, text: str, state: str, sdata: dict) -> Optional[Screen]:
    user = s.query(User).filter_by(telegram_id=tid).one()
    if state == "ins_search":
        clear_state(s, tid)
        return ui.search_results(s, user, sdata["account_id"], text)
    if state == "rsk_edit":
        return ui.risk_edit_value(s, user, sdata, text)
    if is_admin(tid):
        if state == "adm_vpsname":
            return adm.vps_add_token(s, tid, text)
        if state == "adm_cap":
            return adm.cap_set(s, tid, sdata["server_id"], text)
        if state == "adm_usrfind":
            clear_state(s, tid)
            return adm.user_detail(s, int(text.strip())) if text.strip().isdigit() else ("Send digits only.", rows([B("Back", "adm:users")]))
    return None


def _enc(tid: int, payload: dict) -> str:
    return get_cipher().encrypt(payload, aad=f"state:{tid}")


def _dec(tid: int, token: str) -> dict:
    return get_cipher().decrypt(token, aad=f"state:{tid}")


def _dead_session(s, tid: int, sdata: dict) -> Optional[Screen]:
    """If the reservation behind this conversation is gone, end the flow BEFORE any more credentials are accepted."""
    user = s.query(User).filter_by(telegram_id=tid).one()
    ok, why = accounts.check_link_session(s, user, sdata.get("pending_id", ""))
    if ok:
        return None
    clear_state(s, tid)
    return why, rows([B("Start again", "lnk:new")], [B("Main menu", "menu:main")])


def _link_login(s, tid: int, sdata: dict, text: str) -> tuple[Optional[Screen], bool]:
    dead = _dead_session(s, tid, sdata)
    if dead:
        return dead, False
    try:
        login = accounts.validate_login(text)
    except accounts.AccountError as exc:
        return (str(exc), rows([B("Cancel", f"lnk:cancel:{sdata['pending_id']}")])), False
    set_state(s, tid, "lnk_server", {**sdata, "enc": _enc(tid, {"login": login})})
    return ("Step 2 of 3 — send the EXACT broker server name:", rows([B("Cancel", f"lnk:cancel:{sdata['pending_id']}")])), True


def _link_server(s, tid: int, sdata: dict, text: str) -> tuple[Optional[Screen], bool]:
    dead = _dead_session(s, tid, sdata)
    if dead:
        return dead, False
    try:
        server = accounts.validate_server(text)
    except accounts.AccountError as exc:
        return (str(exc), rows([B("Cancel", f"lnk:cancel:{sdata['pending_id']}")])), False
    prev = _dec(tid, sdata["enc"])
    set_state(s, tid, "lnk_password", {**sdata, "enc": _enc(tid, {**prev, "server": server})})
    return ("Step 3 of 3 — send your MT4/MT5 TRADING password (not your main account password). The message is deleted immediately:",
            rows([B("Cancel", f"lnk:cancel:{sdata['pending_id']}")])), True


def _link_submit(s, tid: int, sdata: dict, password: str) -> Screen:
    user = s.query(User).filter_by(telegram_id=tid).one()
    prev = _dec(tid, sdata["enc"])
    try:
        accounts.submit_credentials(s, user, sdata["pending_id"], prev["login"], prev["server"], password)
    except accounts.AccountError as exc:
        clear_state(s, tid)
        return str(exc), rows([B("Start again", "lnk:new")])
    clear_state(s, tid)
    return ("Credentials received and stored encrypted. Connecting your account now — this usually takes 1–2 minutes. "
            "I will message you with the result. Nothing is connected yet.", rows([B("My accounts", "menu:accts")]))


# ---------------------------------------------------------------------------- async entry points
async def _loops_info() -> tuple[dict, str]:
    sup = runtime.get("supervisor")
    loops = sup.status() if sup else {}
    return loops, await run_db(lambda s: integrity_check(), write=False)


async def handle_callback(cq: dict) -> None:
    tg = get_telegram()
    tid = cq["from"]["id"]
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    data = cq.get("data", "")
    await tg.answer_callback(cq["id"])
    if chat_id is None or (msg.get("chat") or {}).get("type") != "private" or rate_limited(tid):
        return
    await run_db(_prepare_user, cq["from"])
    if data == "adm:backup" and is_admin(tid):
        st = get_settings()
        try:
            path = await asyncio.to_thread(backup_database, st.db_path, st.backups_path, st.backup_retention)
            await send(chat_id, (f"Backup created: {path.split('/')[-1]}", rows([B("« Admin", "adm:home")])))
        except Exception as exc:  # noqa: BLE001
            await send(chat_id, (f"Backup FAILED: {type(exc).__name__}", rows([B("« Admin", "adm:home")])))
        return
    loops, db_ok = ({}, "unknown")
    if data == "adm:health":
        loops, db_ok = await _loops_info()
    screen = await run_db(_callback, tid, data, loops, db_ok)
    await send(chat_id, screen, msg.get("message_id"))


async def handle_message(m: dict) -> None:
    tg = get_telegram()
    chat = m.get("chat") or {}
    from_ = m.get("from") or {}
    tid, chat_id, mid = from_.get("id"), chat.get("id"), m.get("message_id")
    text = m.get("text")
    if not tid or chat.get("type") != "private":
        return
    if rate_limited(tid):
        return
    info, _ = await run_db(_prepare_user, from_)
    if info["banned"]:
        return
    state, sdata = await run_db(get_state, tid, write=False)

    # ---- credential collection: delete the user's message FIRST, before anything else happens
    if state in ("lnk_login", "lnk_server", "lnk_password") and text is not None:
        deleted = await tg.delete_message(chat_id, mid)
        warn = "" if deleted else DEL_WARN
        if state == "lnk_password":
            try:
                screen = await run_db(_link_submit, tid, sdata, text)
            except Exception as exc:  # noqa: BLE001 - never include exception details (could echo secrets)
                log.error("credential submit failed (%s)", type(exc).__name__)
                await run_db(clear_state, tid)
                screen = ("Something went wrong while saving your details. Nothing was connected. Please try again later.", rows([B("Main menu", "menu:main")]))
        else:
            fn = _link_login if state == "lnk_login" else _link_server
            screen, _ok = await run_db(fn, tid, sdata, text)
        await send(chat_id, (screen[0] + warn, screen[1]))
        return
    if text is None:
        return                      # ignore photos/files etc. while not in a media flow

    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        loops, db_ok = ({}, "unknown")
        if cmd == "/system_health" and is_admin(tid):
            loops, db_ok = await _loops_info()
        screen = await run_db(_command, tid, cmd, loops, db_ok)
        if screen:
            await send(chat_id, screen)
        return
    if state:
        screen = await run_db(_text_flow, tid, text, state, sdata)
        if screen:
            await send(chat_id, screen)
            return
    await send(chat_id, ("Use the menu below.", rows([B("Main menu", "menu:main")])))


async def handle_update(update: dict) -> None:
    try:
        if "callback_query" in update:
            await handle_callback(update["callback_query"])
        elif "message" in update:
            await handle_message(update["message"])
    except Exception as exc:  # noqa: BLE001
        log.error("update handling failed: %s", type(exc).__name__, exc_info=True)
