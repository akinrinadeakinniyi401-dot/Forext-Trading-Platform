"""Python <-> EA bridge, end to end.

What this proves: the REAL Python Bridge sends PING (and every other operation) and receives the EA's answer, including the nonce echo,
for a model of the EA that mirrors mt5/ForexExecutionAgent.mq5 step by step, and that the conditions which silently broke EA 1.1.0
(exclusive open, returned path prefix, broken enumeration) are survived by the 1.2.0 algorithm.
What it cannot prove: MetaTrader's own file semantics. That is verified on the VPS by `python -m agent bridgetest` (see docs)."""
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from agent import diagnostics as dg
from agent import worker as worker_mod
from agent.bridge import SLOT_STEM, Bridge, BridgeTimeout
from agent.main import main as agent_main
from agent.terminal_manager import TerminalInstance
from app.database.models import Job, TradingAccount
from app.database.session import run_sync
from tests.execution.fake_terminal import FakeEA
from tests.execution.test_agent_end_to_end import env, fast_worker, link_account, wait_for  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def ea_factory(tmp_path):
    made = []

    def make(**kw):
        files = tmp_path / f"t{len(made)}" / "MQL5" / "Files"
        files.mkdir(parents=True)
        ea = FakeEA(files, "12345678", "pw", **kw)
        ea.start()
        made.append(ea)
        return ea, Bridge(files)

    yield make
    for e in made:
        e.stop()


# ------------------------------------------------------------------ PING works end to end
def test_ping_round_trip_returns_the_eas_answer_with_the_echoed_nonce(ea_factory):
    ea, b = ea_factory()
    r = b.ping(timeout=3)
    assert r["ok"] and r["nonce_ok"] and r["login"] == "12345678" and r["ea_version"] == "1.2.0" and r["chart_symbol"] == "EURUSD"
    assert r["req_id"] and Path(r["data_path"]) == ea.files_dir.parent.parent
    assert not list(b.inbox.glob("*")) and not list(b.outbox.glob("*"))                       # request consumed, response consumed
    log = " ".join(b.ea_log_tail(20))
    assert "request file=" in log and "op=PING" in log and "response written" in log          # the EA logged discovery, parsing and the answer


def test_every_operation_still_works_through_the_new_bridge_and_orders_stay_idempotent(ea_factory):
    ea, b = ea_factory()
    assert b.request("ACCOUNT", timeout=3)["equity"] == "1000"
    assert len(b.request("SYMBOLS", timeout=3)["rows"]) == 1
    order = {"cmd_id": "c-1", "symbol": "EURUSD", "dir": "BUY", "volume": 0.05, "sl": 1.09, "tp": 0, "magic": 1, "comment": "x1", "deviation": 10}
    first = b.request("OPEN", order, timeout=3)
    again = b.request("OPEN", order, timeout=3)                                                # redelivery of the same command id
    assert first["ticket"] == again["ticket"] and again.get("replayed") == "1" and ea.orders_sent == 1
    assert len(b.request("POSITIONS", timeout=3)["rows"]) == 1
    no_sl = b.request("OPEN", {**order, "cmd_id": "c-2", "sl": 0, "comment": "x2"}, timeout=3)
    assert not no_sl["ok"] and "Stop Loss" in no_sl["error"] and ea.orders_sent == 1           # safety check preserved


@pytest.mark.parametrize("body", [
    b"op=PING\nid=abc\nnonce=n1\n",
    b"op=PING\r\nid=abc\r\nnonce=n1\r\n",
    b"\xef\xbb\xbfop=PING\r\nid=abc\r\nnonce=n1\r\n",
    b"op=PING\nnonce=n1\n",                                                                    # no id line at all
])
def test_request_files_are_parsed_whatever_the_line_endings_or_bom(ea_factory, body):
    ea, b = ea_factory()
    (b.inbox / "req1.cmd").write_bytes(body)
    deadline = time.time() + 3
    while time.time() < deadline and not (b.outbox / "req1.res").exists():
        time.sleep(0.02)
    text = (b.outbox / "req1.res").read_text()                                                 # named from the FILE NAME
    assert "status=OK" in text and "nonce=n1" in text and text.rstrip().endswith("#END")


# ------------------------------------------------------------------ the defects of EA 1.1.0 and their fixes
@pytest.mark.parametrize("fault", [{"lock_forever": True}, {"enum_mode": "prefixed"}], ids=["handle-held-by-another-process", "find-returns-path-prefix"])
def test_legacy_algorithm_goes_silent_under_these_faults_but_1_2_0_answers(ea_factory, fault):
    _, healthy_legacy = ea_factory(legacy=True)
    assert healthy_legacy.ping(timeout=3)["ok"]                      # the model is not rigged: legacy works on a clean machine
    _, broken_legacy = ea_factory(legacy=True, **fault)
    with pytest.raises(BridgeTimeout):
        broken_legacy.ping(timeout=1.0)                              # exactly the reported symptom: no response, nothing logged
    assert broken_legacy.ea_log_tail() == []
    _, fixed = ea_factory(**fault)
    assert fixed.ping(timeout=3)["nonce_ok"]


def test_enumeration_failure_is_diagnosed_and_bypassed_by_the_slot_transport(ea_factory):
    ea, b = ea_factory(enum_mode="broken")
    with pytest.raises(BridgeTimeout):
        b.ping(timeout=0.8)
    res = b.selftest(probe_timeout=3, ping_timeout=1.0)
    assert res["verdict"] == "slots_ok" and b.transport == "slots" and res["probe"]["find_err"] == "4099"
    for _ in range(6):                                               # the slot transport is a full replacement, serial and reliable
        assert b.ping(timeout=3)["nonce_ok"]
    order = {"cmd_id": "s-1", "symbol": "EURUSD", "dir": "SELL", "volume": 0.05, "sl": 1.2, "tp": 0, "magic": 1, "comment": "s1", "deviation": 10}
    a, c = b.request("OPEN", order, timeout=3), b.request("OPEN", order, timeout=3)
    assert a["ticket"] == c["ticket"] and ea.orders_sent == 1


def test_probe_exposes_what_the_ea_sees_when_it_cannot_open_requests(ea_factory):
    ea, b = ea_factory(fail_open=True)
    res = b.selftest(probe_timeout=3, ping_timeout=1.0)
    assert res["verdict"] == "request_path_failed" and b.transport == "enum"
    p = res["probe"]
    assert p["last_open_err"] == "5004" and int(p["open_fail_total"]) >= 1 and ".cmd" in p["in_listing"]
    assert any("cannot open request" in line and "err=5004" in line for line in res["ea_log"])


def test_a_muted_ea_is_distinguished_from_a_broken_request_path(ea_factory):
    ea, b = ea_factory()
    ea.mute = True
    res = b.selftest(probe_timeout=0.6, ping_timeout=0.6)
    assert res["verdict"] == "ea_not_servicing_bridge" and res["probe"] is None


def test_stale_and_incomplete_responses_are_never_taken_for_the_answer(ea_factory):
    ea, b = ea_factory()
    ea.mute = True
    (b.outbox / "fixed1.res").write_text("status=OK\nreq_id=SOMEONE-ELSE\n#END\n")             # answer to an older request
    with pytest.raises(BridgeTimeout):
        b.request("PING", {"nonce": "n"}, timeout=0.5, req_id="fixed1")
    assert not (b.outbox / "fixed1.res").exists()
    (b.outbox / "fixed2.res").write_text("status=OK\nlogin=1\n")                                # half written: no #END yet

    def finish():
        time.sleep(0.4)
        (b.outbox / "fixed2.res").write_text("status=OK\nlogin=1\nreq_id=fixed2\n#END\n")
    threading.Thread(target=finish).start()
    assert b.request("PING", timeout=3, req_id="fixed2")["login"] == "1"


def test_bridgetest_cli_reports_success_for_a_running_terminal(ea_factory, monkeypatch, tmp_path, capsys):
    ea, b = ea_factory()
    monkeypatch.setenv("AGENT_HOME", str(tmp_path / "home"))
    rc = agent_main(["bridgetest", "--files-dir", str(ea.files_dir)])
    out = capsys.readouterr().out
    assert rc == 0 and "verdict   : ok" in out and "PING" in out and "request file=" in out


# ------------------------------------------------------------------ through the worker (production code path)
@pytest.fixture(autouse=False)
def quick(monkeypatch):
    monkeypatch.setattr(worker_mod, "ATTACH_TIMEOUT", 0.8)
    monkeypatch.setattr(worker_mod, "BRIDGE_SELFTEST_AFTER", 0.3)
    monkeypatch.setattr(worker_mod, "START_TIMEOUT_NO_LOGIN", 600)


def status(acct_id):
    return run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False)


def admin_text():
    return next(j.payload["text"] for j in run_sync(lambda s: s.query(Job).order_by(Job.created_at).all(), write=False) if "LOGIN FAILED (diagnostics)" in j.payload["text"])


def test_account_links_even_when_directory_enumeration_is_broken(env, quick):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_kw["enum_mode"] = "broken"
    acct_id, term_id = link_account(sid, password="pw-secret!")
    assert wait_for(lambda: status(acct_id) == "ACTIVE", agent, 40)
    w = agent.workers[term_id]
    assert w.bridge.transport == "slots" and w.bridge_selftest["verdict"] == "slots_ok" and w.ea_info["bridge_transport"] == "slots"
    assert launcher.eas and all(e.orders_sent == 0 for e in launcher.eas.values())


def test_request_path_failure_names_the_eas_own_numbers_and_keeps_its_log(env, quick):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_kw["fail_open"] = True
    acct_id, term_id = link_account(sid, password="pw-secret!")
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    admin = admin_text()
    assert "Cause: ea_bridge_request_failed" in admin and "last_open_err=5004" in admin and "[bridge self-test]" in admin
    bundle = next((tmp / "diagnostics").glob("*ea_bridge_request_failed"))
    assert "cannot open request" in "".join(p.read_text() for p in (bundle / "bridge").glob("*ea_log.txt"))
    import json
    report = json.loads((bundle / "report.json").read_text())
    assert report["evidence"]["bridge_selftest"]["verdict"] == "request_path_failed"
    assert report["mql_experts_log_captured"] is True and any(c["bytes"] for c in report["log_capture"])
    assert (bundle / "mql_logs" / "directory_listing.txt").exists()
    assert "pw-secret!" not in "".join(p.read_text(errors="ignore") for p in bundle.rglob("*") if p.is_file())


def test_the_original_symptom_is_now_a_precise_report_not_a_silent_timeout(env, quick):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_kw.update(legacy=True, lock_forever=True)            # an EA that behaves like 1.1.0 on a machine where a handle is held
    acct_id, term_id = link_account(sid, password="pw-secret!")
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    admin = admin_text()
    assert "Cause: ea_bridge_silent" in admin and "does not answer even the fixed-name probe" in admin
    assert "[bridge self-test] verdict=ea_not_servicing_bridge" in admin


def test_a_terminal_that_ignored_portable_mode_is_rejected(env, quick):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_kw["portable"] = False
    acct_id, term_id = link_account(sid, password="pw-secret!")
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    assert "Cause: ea_not_portable" in admin_text()


def test_data_written_under_appdata_is_detected_as_non_portable(env, quick, monkeypatch):
    tc, sid, agent, launcher, tmp = env
    roaming = tmp / "Roaming"
    stray = roaming / "MetaQuotes" / "Terminal" / "ABC123" / "MQL5" / "Files" / "bridge"
    stray.mkdir(parents=True)
    (stray / "status.txt").write_text("ea_version=1.2.0\nstate=running\n")
    monkeypatch.setenv("APPDATA", str(roaming))
    launcher.attach_symbols = set()                                   # EA never shows up in the agent's folder
    acct_id, term_id = link_account(sid, password="pw-secret!")
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    assert "Cause: ea_not_portable" in admin_text() and len(launcher.launched) == 1


# ------------------------------------------------------------------ diagnostics capture
def test_log_reading_falls_back_when_metatrader_holds_the_file_and_failures_are_recorded(tmp_path, monkeypatch):
    f = tmp_path / "20261212.log"
    f.write_bytes(b"\xff\xfe" + "FEA init ok".encode("utf-16-le"))
    real = dg._plain_read
    monkeypatch.setattr(dg, "_plain_read", lambda p: (_ for _ in ()).throw(PermissionError("locked")))
    raw, err = dg.robust_read(f)
    assert raw and b"F\x00E\x00A\x00" in raw and err == ""                                   # copy fallback worked
    monkeypatch.setattr(dg.shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked")))
    raw, err = dg.robust_read(f)
    assert raw is None and "read:PermissionError" in err and "copy:PermissionError" in err    # never silent
    cap = []
    dg._copy_text(f, tmp_path / "out.txt", [], cap)
    assert cap[0]["bytes"] is None and "PermissionError" in cap[0]["error"] and not (tmp_path / "out.txt").exists()


def test_graceful_stop_asks_metatrader_to_close_before_killing_it(tmp_path, monkeypatch):
    import agent.terminal_manager as tm
    calls = []

    class Proc:
        pid = 777
        def __init__(self): self.alive = True
        def poll(self): return None if self.alive else 0
        def terminate(self): calls.append("terminate"); self.alive = False
        def kill(self): calls.append("kill"); self.alive = False
        def wait(self, timeout=None): calls.append("wait")

    monkeypatch.setattr(tm.sys, "platform", "win32")
    monkeypatch.setattr(tm.subprocess, "run", lambda cmd, **k: calls.append(" ".join(cmd)))
    inst = TerminalInstance(str(tmp_path / "t"), str(tmp_path / "tpl"), "tid", "MT5", "exness")
    inst._proc = Proc()
    inst.stop(graceful=True)
    assert calls[0] == "taskkill /PID 777" and "/F" not in calls[0]                          # WM_CLOSE first: MetaTrader flushes its logs
    assert "terminate" in calls and calls.index("terminate") > 0                             # forced only because the fake never exited
    calls.clear()
    inst._proc = Proc()
    inst.stop()
    assert calls[0] == "terminate"                                                           # non-graceful stop is unchanged


# ------------------------------------------------------------------ the EA sources match the protocol the model and Python implement
@pytest.mark.parametrize("rel,mql", [("mt5/ForexExecutionAgent.mq5", "MQL5"), ("mt4/ForexExecutionAgent.mq4", "MQL4")])
def test_ea_source_implements_the_protocol_the_bridge_expects(rel, mql):
    src = (ROOT / rel).read_text()

    def body(name):
        m = re.search(r"\n(?:bool|void|int|string)\s+" + name + r"\(.*?\n\}\n", src, re.S)
        assert m, name
        return m.group(0)

    assert f'#define SLOT_FILE "{SLOT_STEM}.cmd"' in src and '#define PROBE_IN "bridge\\\\probe_in.txt"' in src
    assert '#define PROBE_OUT "bridge\\\\probe_out.txt"' in src and '#define LOG_FILE "bridge\\\\ea_log.txt"' in src
    read_all = body("ReadAll")
    assert "FILE_READ | FILE_BIN | FILE_SHARE_READ | FILE_SHARE_WRITE" in read_all and "FILE_TXT" not in read_all and "GetLastError()" in read_all
    write = body("WriteAtomic")
    assert 'tmp = path + ".tmp"' in write and "FileMove(tmp, 0, path, FILE_REWRITE)" in write and "FILE_SHARE_READ | FILE_SHARE_WRITE" in write
    find = body("FindRequests")
    assert "BaseName(name)" in find and 'FileFindFirst(IN_DIR + "*.cmd"' in find and "FileIsExist(IN_DIR + SLOT_FILE)" in find
    handle = body("HandleRequest")
    assert 'StringSubstr(base, 0, StringLen(base) - 4)' in handle and 'OUT_DIR + stem + ".res"' in handle          # response named from the FILE NAME
    assert '"req_id=" + id + "\\n#END\\n"' in handle and "WriteAtomic(resp_path" in handle
    assert 'FLog("request file="' in handle and 'FLog("response written' in handle and 'FLogLimited("openfail"' in handle
    assert "ProcessProbe();" in body("OnTimer") and 'Out("nonce", P("nonce"))' in src
    assert "StringCompare(TerminalInfoString(TERMINAL_PATH), DataPath(), false)" in src and 'FLog("init version="' in src
    ping = body("OpPing")
    for key in ('"ea_version"', '"data_path"', '"nonce"', '"login"', '"connected"'):
        assert key in ping, key
    # nothing in the request path may use text-mode file handling any more
    assert "FILE_TXT" not in read_all + write + find + handle
    code = re.sub(r"//[^\n]*", "", re.sub(r'"(\\.|[^"\\])*"', '""', src))
    assert code.count("{") == code.count("}") and code.count("(") == code.count(")") and code.count("[") == code.count("]")
