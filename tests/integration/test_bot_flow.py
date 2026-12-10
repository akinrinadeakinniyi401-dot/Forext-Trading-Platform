import glob
import logging

import pytest
from sqlalchemy import select

from app.bot import dispatcher
from app.database.models import (EncryptedCredential, Job, OpenPosition, PendingConnection, TerminalInstance, TradeCommand,
                                 TradingAccount, User, UserStrategyConfig, RiskConfig)
from app.database.session import run_sync
from app.monitoring.agent_sync import process_sync
from app.orchestrator import loops
from app.subscriptions import service as subs
from app.vps_manager import service as vps
from tests.helpers import add_instrument, make_active_account, make_server, make_user

USER, OTHER, ADMIN = 2000, 3000, 111
_mid = {"n": 1000}


def msg(tid, text):
    _mid["n"] += 1
    return {"message": {"message_id": _mid["n"], "from": {"id": tid, "username": f"u{tid}"}, "chat": {"id": tid, "type": "private"}, "text": text}}, _mid["n"]


def cb(tid, data):
    return {"callback_query": {"id": "cb", "from": {"id": tid, "username": f"u{tid}"}, "data": data,
                               "message": {"message_id": 1, "chat": {"id": tid, "type": "private"}}}}


async def say(tid, text):
    u, mid = msg(tid, text)
    await dispatcher.handle_update(u)
    return mid


async def press(tid, data):
    await dispatcher.handle_update(cb(tid, data))


async def drain():
    await loops.job_worker_loop()


def all_text(tg, chat=None):
    return "\n".join(tg.texts(chat))


async def link_account(tg, password="S3cretPass!", login="12345678", server="Exness-MT5Trial9", tid=USER):
    await say(tid, "/start")
    await press(tid, "tos:yes")
    await press(tid, "lnk:new")
    await press(tid, "lnk:plat:MT5")
    await press(tid, "lnk:brk:MT5:exness")
    ids = [await say(tid, login), await say(tid, server), await say(tid, password)]
    return ids


@pytest.fixture
def server():
    return run_sync(lambda s: make_server(s, cap=2).id)


async def test_full_account_linking_flow_deletes_credentials_and_never_stores_plaintext(tg, server, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    ids = await link_account(tg)
    # every credential message deleted
    assert [d[1] for d in tg.deleted] == ids
    # the password message was deleted BEFORE any later message was sent to the user
    pw_idx = tg.order.index(("delete", USER, ids[2]))
    assert all(e[0] != "send" or "Credentials received" not in e[2] for e in tg.order[:pw_idx])
    assert any("Credentials received" in e[2] for e in tg.order[pw_idx + 1:] if e[0] in ("send", "edit"))
    assert "Nothing is connected yet" in all_text(tg, USER)          # never claims success before authentication

    def check(s):
        acct = s.scalar(select(TradingAccount))
        assert acct.status == "CONNECTING" and acct.login_masked.endswith("5678") and "1234" not in acct.login_masked[:4]
        cred = s.scalar(select(EncryptedCredential))
        assert "S3cretPass" not in cred.ciphertext and cred.ciphertext.startswith("v1.")
        term = s.get(TerminalInstance, acct.terminal_id)
        assert term.status == "CONNECTING" and term.desired_state == "RUNNING"
        return acct.id, term.id, term.server_id
    acct_id, term_id, server_id = run_sync(check, write=False)

    # no plaintext anywhere on disk (db, wal) or in logs
    for f in glob.glob(str(tmp_path / "test.db*")):
        data = open(f, "rb").read()
        assert b"S3cretPass" not in data and b"12345678" not in data, f
    assert "S3cretPass" not in caplog.text and "S3cretPass" not in all_text(tg)
    state = run_sync(lambda s: s.query(User).filter_by(telegram_id=USER).one() and __import__("app.bot.ui", fromlist=["x"]).get_state(s, USER), write=False)
    assert state[0] is None                                           # conversation state cleared

    # the assigned VPS (and only it) can fetch the credentials
    from app.accounts.service import get_credentials_for_terminal
    creds = run_sync(get_credentials_for_terminal, server_id, term_id)
    assert creds["password"] == "S3cretPass!" and creds["login"] == "12345678"
    other_server = run_sync(lambda s: make_server(s, "other", cap=2).id)
    assert run_sync(get_credentials_for_terminal, other_server, term_id) is None

    # VPS reports successful authentication -> user is told, account becomes ACTIVE
    report = {"terminals": [{"terminal_id": term_id, "status": "ACTIVE",
                             "account": {"balance": 500, "equity": 500, "margin": 0, "free_margin": 500, "currency": "USD", "leverage": 500,
                                         "is_demo": True, "margin_mode": "HEDGING"}, "positions": []}]}
    run_sync(lambda s: process_sync(s, s.get(__import__("app.database.models", fromlist=["x"]).VpsServer, server_id), report))
    await drain()
    text = all_text(tg, USER)
    assert "ACCOUNT CONNECTED SUCCESSFULLY" in text and "Platform: MT5" in text and "Balance: 500.00 USD" in text
    assert "Trading status: OFF" in text
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE"


async def test_failed_message_deletion_is_reported_not_hidden(tg, server):
    tg.delete_ok = False
    await link_account(tg)
    text = all_text(tg, USER)
    assert "could NOT delete" in text
    assert tg.deleted == []


async def test_input_validation_keeps_user_in_flow(tg, server):
    await say(USER, "/start")
    await press(USER, "tos:yes")
    await press(USER, "lnk:brk:MT5:exness")
    await say(USER, "abc")
    assert "4-12 digits" in all_text(tg, USER)
    await say(USER, "12345678")
    await say(USER, "bad server!!!")
    assert "server name" in all_text(tg, USER)
    state = run_sync(lambda s: __import__("app.bot.ui", fromlist=["x"]).get_state(s, USER), write=False)
    assert state[0] == "lnk_server"


async def test_capacity_exhausted_user_is_pending_and_no_password_prompt(tg):
    run_sync(lambda s: make_server(s, cap=1))
    await link_account(tg, tid=USER)                       # takes the only slot
    await say(OTHER, "/start")
    await press(OTHER, "tos:yes")
    await press(OTHER, "lnk:brk:MT5:exness")
    text = all_text(tg, OTHER)
    assert "PENDING" in text and "not yet been connected" in text or "has not yet been connected" in text
    assert "trading password" not in text.lower().split("pending")[-1]
    state = run_sync(lambda s: __import__("app.bot.ui", fromlist=["x"]).get_state(s, OTHER), write=False)
    assert state[0] is None                                 # bot is NOT waiting for credentials
    await say(OTHER, "12345678")                            # even if they type something, nothing is stored
    assert run_sync(lambda s: s.query(TradingAccount).filter_by(user_id=s.query(User).filter_by(telegram_id=OTHER).one().id).count(), write=False) == 0
    await drain()
    assert any("VPS CAPACITY ALERT" in t for t in tg.texts(ADMIN))


async def test_user_cannot_access_another_users_account(tg, server):
    await link_account(tg)
    acct_id = run_sync(lambda s: s.scalar(select(TradingAccount.id)), write=False)
    await say(OTHER, "/start")
    await press(OTHER, "tos:yes")
    for data in (f"acc:open:{acct_id}", f"pos:all:{acct_id}", f"acc:disc:{acct_id}", f"tr:start:{acct_id}", f"rsk:menu:{acct_id}", f"ins:menu:{acct_id}"):
        before = len(tg.edits)
        await press(OTHER, data)
        assert "not found" in tg.edits[-1][2] and len(tg.edits) == before + 1, data
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "CONNECTING"   # untouched
    assert run_sync(lambda s: s.query(TradeCommand).count(), write=False) == 0


async def test_admin_commands_only_for_configured_admin(tg, server):
    await say(OTHER, "/start")
    await say(OTHER, "/admin")
    await say(OTHER, "/servers")
    await press(OTHER, "adm:home")
    assert "ADMIN CONTROL PANEL" not in all_text(tg, OTHER) and "Not authorised" in all_text(tg, OTHER)
    await say(ADMIN, "/admin")
    assert "ADMIN CONTROL PANEL" in all_text(tg, ADMIN)
    assert "Available Terminal Slots: 2" in all_text(tg, ADMIN)


async def test_instruments_strategy_per_symbol_and_risk_settings(tg, server):
    from app.bot.ui import sym_hash
    def setup(s):
        u = make_user(s, USER)
        srv = s.get(__import__("app.database.models", fromlist=["x"]).VpsServer, server)
        acct, _ = make_active_account(s, u, srv)
        for sym in ("XAUUSDm", "EURUSDm", "GBPJPYm"):
            add_instrument(s, acct, sym)
        return acct.id
    acct_id = run_sync(setup)
    for sym, code in (("XAUUSDm", "m"), ("EURUSDm", "t"), ("GBPJPYm", "b")):
        await press(USER, f"ins:set:{acct_id}:{sym_hash(sym)}:{code}")
    await press(USER, f"ins:set:{acct_id}:{sym_hash('EURUSDm')}:a")          # switch one to AUTO
    cfgs = {c.broker_symbol: c.strategy_id for c in run_sync(lambda s: s.query(UserStrategyConfig).all(), write=False)}
    assert cfgs == {"XAUUSDm": "momentum_scalping", "EURUSDm": "AUTO", "GBPJPYm": "breakout_trading"}
    await press(USER, f"acc:open:{acct_id}")
    dash = tg.edits[-1][2]
    assert "XAUUSDm: Momentum Scalping" in dash and "EURUSDm: Automatic Selection" in dash and "GBPJPYm: Breakout Trading" in dash
    # per-instrument disable does not touch the account
    await press(USER, f"ins:tog:{acct_id}:{sym_hash('GBPJPYm')}")
    assert run_sync(lambda s: s.query(UserStrategyConfig).filter_by(broker_symbol="GBPJPYm").one().enabled, write=False) is False
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).trading_status, write=False) == "ACTIVE"
    # risk settings: validated numbers only
    await press(USER, f"rsk:edit:{acct_id}:mp")
    await say(USER, "abc")
    assert "between 1 and 50" in all_text(tg, USER)
    await say(USER, "7")
    assert run_sync(lambda s: s.query(RiskConfig).one().max_positions, write=False) == 7
    await press(USER, f"rsk:mode:{acct_id}:P")
    assert run_sync(lambda s: s.query(RiskConfig).one().size_mode, write=False) == "PERCENT"


async def test_start_pause_rules_and_demo_gate(tg, server):
    from app.bot.ui import sym_hash
    def setup(s):
        u = make_user(s, USER, tos=True)
        srv = s.get(__import__("app.database.models", fromlist=["x"]).VpsServer, server)
        acct, _ = make_active_account(s, u, srv, demo=True)
        acct.trading_status = "OFF"
        add_instrument(s, acct, "EURUSDm")
        real, _ = make_active_account(s, u, srv, login="99990000", demo=False, magic=5000002)
        real.trading_status = "OFF"
        add_instrument(s, real, "EURUSDm")
        return acct.id, real.id
    demo_id, real_id = run_sync(setup)
    await press(USER, f"tr:start:{demo_id}")
    assert "do not have an active subscription" in tg.edits[-1][2] and "no instrument has a strategy" in tg.edits[-1][2]
    run_sync(lambda s: subs.activate(s, s.query(User).one(), 30, ADMIN))
    await press(USER, f"ins:set:{demo_id}:{sym_hash('EURUSDm')}:t")
    await press(USER, f"tr:start:{demo_id}")
    assert run_sync(lambda s: s.get(TradingAccount, demo_id).trading_status, write=False) == "ACTIVE"
    await press(USER, f"tr:pause:{demo_id}")
    assert run_sync(lambda s: s.get(TradingAccount, demo_id).trading_status, write=False) == "PAUSED"
    assert "not closed" in tg.edits[-1][2]
    await press(USER, f"ins:set:{real_id}:{sym_hash('EURUSDm')}:t")
    await press(USER, f"tr:start:{real_id}")                 # platform is in DEMO mode -> real accounts blocked
    assert "DEMO mode" in tg.edits[-1][2]
    assert run_sync(lambda s: s.get(TradingAccount, real_id).trading_status, write=False) == "OFF"


async def test_close_all_requires_confirmation_and_queues_closes(tg, server):
    def setup(s):
        u = make_user(s, USER)
        srv = s.get(__import__("app.database.models", fromlist=["x"]).VpsServer, server)
        acct, _ = make_active_account(s, u, srv)
        for i in range(3):
            s.add(OpenPosition(account_id=acct.id, ticket=str(100 + i), symbol="EURUSDm", direction="BUY", volume=0.1, open_price=1.1, sl=1.09))
        return acct.id
    acct_id = run_sync(setup)
    await press(USER, f"pos:allq:{acct_id}")
    assert "CLOSE ALL POSITIONS" in tg.edits[-1][2]
    assert run_sync(lambda s: s.query(TradeCommand).count(), write=False) == 0        # nothing until confirmed
    await press(USER, f"pos:all:{acct_id}")
    cmds = run_sync(lambda s: s.query(TradeCommand).all(), write=False)
    assert len(cmds) == 3 and {c.kind for c in cmds} == {"CLOSE"} and {c.source for c in cmds} == {"USER"}
    await press(USER, f"pos:all:{acct_id}")                  # double tap within the same minute: idempotent
    assert run_sync(lambda s: s.query(TradeCommand).count(), write=False) == 3


async def test_disconnect_revokes_credentials_wipes_terminal_and_reassigns_slot(tg):
    srv_id = run_sync(lambda s: make_server(s, cap=1).id)
    await link_account(tg)
    await say(OTHER, "/start")
    await press(OTHER, "tos:yes")
    await press(OTHER, "lnk:brk:MT5:exness")                 # waiting: server full
    acct_id, term_id = run_sync(lambda s: (s.scalar(select(TradingAccount.id)), s.scalar(select(TerminalInstance.id))), write=False)
    await press(USER, f"acc:discq:{acct_id}")
    await press(USER, f"acc:disc:{acct_id}")
    def check(s):
        cred = s.scalar(select(EncryptedCredential))
        assert cred.ciphertext == "" and cred.revoked_at is not None
        assert s.get(TradingAccount, acct_id).status == "REVOKED"
        assert s.get(TerminalInstance, term_id).status == "STOPPING"
    run_sync(check)
    from app.database.models import VpsServer
    resp = run_sync(lambda s: process_sync(s, s.get(VpsServer, srv_id), {"terminals": []}))
    assert resp["terminals"] == [{"terminal_id": term_id, "action": "stop_wipe", "platform": "MT5"}]
    assert run_sync(lambda s: __import__("app.accounts.service", fromlist=["x"]).get_credentials_for_terminal(s, srv_id, term_id)) is None
    run_sync(lambda s: process_sync(s, s.get(VpsServer, srv_id), {"terminals": [{"terminal_id": term_id, "status": "STOPPED"}]}))
    assert run_sync(lambda s: s.get(TerminalInstance, term_id).status, write=False) == "RELEASED"
    assert run_sync(lambda s: s.query(PendingConnection).filter_by(status="SLOT_RESERVED").count(), write=False) == 1   # waiting user got the slot
    await drain()
    assert "A TRADING SLOT IS NOW AVAILABLE" in all_text(tg, OTHER)


async def test_auth_failure_deletes_credentials_and_tells_user(tg, server):
    await link_account(tg, password="WrongPass1")
    from app.database.models import VpsServer
    term_id = run_sync(lambda s: s.scalar(select(TerminalInstance.id)), write=False)
    run_sync(lambda s: process_sync(s, s.get(VpsServer, server), {"terminals": [{"terminal_id": term_id, "status": "AUTH_FAILED", "error": "x"}]}))
    await drain()
    assert "ACCOUNT CONNECTION FAILED" in all_text(tg, USER) and "credentials were deleted" in all_text(tg, USER)
    assert run_sync(lambda s: s.scalar(select(EncryptedCredential.ciphertext)), write=False) == ""
    assert "CONNECTED SUCCESSFULLY" not in all_text(tg, USER)


async def test_terms_must_be_accepted_first(tg, server):
    await say(USER, "/start")
    assert "TERMS AND RISK DISCLOSURE" in all_text(tg, USER) and "NOT guaranteed secure" in all_text(tg, USER)
    await press(USER, "lnk:new")
    assert "TERMS AND RISK DISCLOSURE" in tg.edits[-1][2]
