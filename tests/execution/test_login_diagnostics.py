"""Login-failure diagnostics: journal parsing, honest failure classes, Render-visible log lines, server mismatch detection."""
import logging

import pytest
from sqlalchemy import select

from agent import worker as worker_mod
from agent.journal import BLOCKED, CONNECTED, INVALID, UNKNOWN, UNREACHABLE, Journal, classify, mask
from app.api.routes import agent as agent_route
from app.database.models import Job, TerminalInstance, TradingAccount, VpsServer
from app.database.session import run_sync
from app.monitoring.agent_sync import process_sync
from tests.execution.fake_terminal import FakeLauncher
from tests.execution.test_agent_end_to_end import env, fast_worker, link_account, wait_for  # noqa: F401

LOGIN = "12345678"


def utf16(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))


# ------------------------------------------------------------------ journal parsing
@pytest.mark.parametrize("line,expected", [
    ("NK 0 10:00:01.1 Network '12345678': authorization on Exness-MT5Real failed (Invalid account)", INVALID),
    ("NK 0 10:00:01.1 Network '12345678': authorization on Exness-MT5Trial9 failed (No connection)", UNREACHABLE),
    ("NK 0 10:00:01.1 Network '12345678': authorization on Exness-MT5Real failed (Account disabled)", BLOCKED),
    ("NK 0 10:00:01.1 Network '12345678': authorized on Exness-MT5Real through Access Point Frankfurt", CONNECTED),
    ("NK 0 10:00:01.1 Terminal MetaTrader 5 started", UNKNOWN),
])
def test_classification(line, expected):
    assert classify(line, LOGIN)["class"] == expected


def test_newest_evidence_wins_and_login_is_masked():
    text = ("Network '12345678': authorization on S failed (No connection)\n"
            "Network '12345678': authorization on S failed (Invalid account)\n")
    d = classify(text, LOGIN)
    assert d["class"] == INVALID and all("12345678" not in l and "****5678" in l for l in d["lines"])
    assert mask("x 12345678 y", LOGIN) == "x ****5678 y"


def test_journal_reads_only_text_written_after_launch_and_handles_utf16(tmp_path):
    jdir = tmp_path / "Logs"
    utf16(jdir / "20261211.log", "Network '12345678': authorization on S failed (Invalid account)\n")      # stale line from the template
    j = Journal(tmp_path, "MT5")
    j.mark()
    assert classify(j.read_new())["class"] == UNKNOWN
    with open(jdir / "20261211.log", "ab") as f:
        f.write("Network '12345678': authorization on S failed (No connection)\n".encode("utf-16-le"))
    assert classify(j.read_new())["class"] == UNREACHABLE
    utf16(jdir / "20261212.log", "Network '12345678': authorized on S through Access Point X\n")             # a brand-new file
    assert classify(j.read_new())["class"] in (CONNECTED, UNREACHABLE)


# ------------------------------------------------------------------ worker + backend, end to end with a simulated terminal
def run_failure(env, journal, monkeypatch, wait=8.0, **timeouts):
    tc, sid, agent, launcher, tmp = env
    launcher.accept_password = "right"
    launcher.journal_text = journal
    for k, v in timeouts.items():
        monkeypatch.setattr(worker_mod, k, v)
    acct_id, term_id = link_account(sid, password="wrong")
    assert wait_for(lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "REVOKED", agent, wait)
    jobs = [j.payload for j in run_sync(lambda s: s.query(Job).order_by(Job.created_at).all(), write=False)]
    user_msg = next(j["text"] for j in jobs if "ACCOUNT CONNECTION FAILED" in j["text"])
    admin_msg = next((j["text"] for j in jobs if "LOGIN FAILED (diagnostics)" in j["text"]), "")
    return user_msg, admin_msg, term_id


def test_invalid_credentials_fail_immediately_with_a_truthful_message(env, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    user_msg, admin_msg, term_id = run_failure(
        env, "Network '{login}': authorization on {server} failed (Invalid account)\n", monkeypatch, START_TIMEOUT_NO_LOGIN=600)
    assert "refused the login on server Exness-Trial" in user_msg and "TRADING password" in user_msg and "credentials were deleted" in user_msg
    assert "Cause: invalid_credentials" in admin_msg and "****5678" in admin_msg and "12345678" not in admin_msg
    assert "Invalid account" in admin_msg
    assert "wrong" not in user_msg + admin_msg
    text = caplog.text
    assert "LOGIN FAILED" in text and "requested_server=Exness-Trial" in text and "class=invalid_credentials" in text and "wrong" not in text.replace("wrongful", "")


def test_unknown_server_is_reported_as_server_problem_not_a_wrong_password(env, monkeypatch):
    user_msg, admin_msg, _ = run_failure(
        env, "Network '{login}': authorization on {server} failed (No connection)\n", monkeypatch,
        START_TIMEOUT_UNREACHABLE=0.3, START_TIMEOUT_NO_LOGIN=600)
    assert "could not reach broker server Exness-Trial" in user_msg and "server list" in user_msg and "wrong password" in user_msg
    assert "Cause: server_unreachable" in admin_msg and "refresh its server list" in admin_msg


def test_no_evidence_is_reported_as_no_result_after_the_timeout(env, monkeypatch):
    user_msg, admin_msg, _ = run_failure(env, None, monkeypatch, START_TIMEOUT_NO_LOGIN=0.4)
    assert "gave no login result" in user_msg and "Cause: no_result" in admin_msg and "Evidence:" in admin_msg and "[EA log]" in admin_msg


def test_old_template_journal_lines_do_not_cause_an_instant_failure(env, monkeypatch):
    tc, sid, agent, launcher, tmp = env
    stale = tmp / "templates" / "MT5_exness" / "Logs" / "20261101.log"
    utf16(stale, "Network '12345678': authorization on X failed (Invalid account)\n")
    launcher.accept_password = "right"
    monkeypatch.setattr(worker_mod, "START_TIMEOUT_NO_LOGIN", 600)
    acct_id, term_id = link_account(sid, password="wrong")
    for _ in range(25):
        agent.cycle()
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "CONNECTING"        # still waiting: the stale line was ignored


def test_successful_login_after_slow_start_is_not_misreported(env, monkeypatch):
    tc, sid, agent, launcher, tmp = env
    monkeypatch.setattr(worker_mod, "START_TIMEOUT_NO_LOGIN", 600)
    acct_id, term_id = link_account(sid, password="good")
    assert wait_for(lambda: run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False) == "ACTIVE", agent)
    rep = agent.workers[term_id].drain()[0]
    assert rep["requested_server"] == "Exness-Trial"


# ------------------------------------------------------------------ backend visibility (Render logs) and server mismatch
def test_render_logs_show_the_flow_without_secrets(caplog):
    from app.accounts import service as accounts
    from tests.helpers import make_server, make_user
    caplog.set_level(logging.INFO)
    def go(s):
        srv = make_server(s, cap=1)
        u = make_user(s, 1)
        p, t = accounts.begin_link(s, u, "MT5", "exness")
        acct = accounts.submit_credentials(s, u, p.id, LOGIN, "Exness-MT5Trial9", "Sup3rSecret!")
        accounts.get_credentials_for_terminal(s, srv.id, t.id)
        report = {"terminals": [{"terminal_id": t.id, "status": "ACTIVE", "account": {"balance": 10, "equity": 10, "is_demo": True,
                                                                                    "server": "Exness-MT5Trial9"}}]}
        process_sync(s, srv, report)
        return srv.id, t.id
    sid, tid = run_sync(go)
    agent_route._log_sync_summary(sid, {"terminals": [{"terminal_id": tid, "status": "ACTIVE"}], "results": []}, {"commands": [], "terminals": [], "approved": True})
    text = caplog.text
    for needle in ("link submitted", "requested_server=Exness-MT5Trial9", "credentials released to VPS", "-> ACTIVE", "authorised on requested server",
                   "agent sync server="):
        assert needle in text, needle
    assert "Sup3rSecret" not in text and LOGIN not in text and "****5678" in text


def test_server_mismatch_is_detected_logged_and_reported(caplog):
    from app.accounts import service as accounts
    from tests.helpers import make_server, make_user
    caplog.set_level(logging.INFO)
    def go(s):
        srv = make_server(s, cap=1)
        u = make_user(s, 1)
        p, t = accounts.begin_link(s, u, "MT5", "exness")
        accounts.submit_credentials(s, u, p.id, LOGIN, "Exness-MT5Trial9", "pw")
        process_sync(s, srv, {"terminals": [{"terminal_id": t.id, "status": "ACTIVE", "account": {"balance": 1, "equity": 1, "is_demo": True,
                                                                                               "server": "Exness-MT5Real10"}}]})
    run_sync(go)
    assert "SERVER MISMATCH" in caplog.text and "requested=Exness-MT5Trial9" in caplog.text and "actual=Exness-MT5Real10" in caplog.text
    assert any("SERVER MISMATCH" in j.payload["text"] for j in run_sync(lambda s: s.query(Job).all(), write=False))


def test_sync_summary_is_throttled_but_reports_changes():
    import logging as lg
    records = []
    class H(lg.Handler):
        def emit(self, r): records.append(r.getMessage())
    h = H(); lg.getLogger("agent_api").addHandler(h); lg.getLogger("agent_api").setLevel(lg.INFO)
    try:
        agent_route._last_summary.clear()
        pl = lambda st: {"terminals": [{"terminal_id": "abcdef123456", "status": st}], "results": []}
        rs = {"commands": [], "terminals": [], "approved": True}
        for _ in range(5):
            agent_route._log_sync_summary("srv-1", pl("CONNECTING"), rs)
        agent_route._log_sync_summary("srv-1", pl("ACTIVE"), rs)
        assert len(records) == 2 and "abcdef12:CONNECTING" in records[0] and "abcdef12:ACTIVE" in records[1]
    finally:
        lg.getLogger("agent_api").removeHandler(h)
