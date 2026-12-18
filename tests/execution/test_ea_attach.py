"""EA attachment, handshake, preserved diagnostics and the read-only probe, using a simulated terminal.

Root cause under test: the EA is attached by [StartUp] Expert/Symbol; when the startup chart symbol does not exist on the broker
(Exness uses suffixes such as EURUSDm) the chart never opens, the EA never runs, and PING is silent forever."""
import json
import os
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from agent import diagnostics as dg
from agent import journal as jr
from agent import worker as worker_mod
from agent.config import AgentConfig
from agent.probe import run_probe
from agent.terminal_manager import SymbolCache, TerminalInstance, chart_candidates, discover_symbols
from agent.worker import version_ge
from app.accounts import service as accounts
from app.database.models import Job, TerminalInstance as TermRow, TradingAccount, VpsServer
from app.database.session import run_sync
from app.monitoring.agent_sync import process_sync
from tests.execution.fake_terminal import FakeLauncher
from tests.execution.test_agent_end_to_end import env, fast_worker, link_account, wait_for  # noqa: F401
from tests.helpers import make_server, make_user

PASSWORD = "pw-secret!"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(worker_mod, "ATTACH_TIMEOUT", 0.4)
    monkeypatch.setattr(worker_mod, "START_TIMEOUT_NO_LOGIN", 600)


def status(acct_id):
    return run_sync(lambda s: s.get(TradingAccount, acct_id).status, write=False)


def jobs():
    return [j.payload["text"] for j in run_sync(lambda s: s.query(Job).order_by(Job.created_at).all(), write=False)]


def all_bytes(bundle: Path) -> bytes:
    return b"".join(f.read_bytes() for f in bundle.rglob("*") if f.is_file())


def assert_no_secret(bundle: Path, *secrets: str):
    blob = all_bytes(bundle)
    for s in secrets:
        assert s.encode() not in blob and s.encode("utf-16-le") not in blob, f"secret {s!r} leaked into diagnostics"


# ------------------------------------------------------------------ the root cause and its fix
def test_ea_attaches_on_a_later_candidate_symbol_and_is_active_only_after_the_handshake(env):
    tc, sid, agent, launcher, tmp = env
    launcher.attach_symbols = {"EURUSDz"}                      # EURUSD / EURUSDm do not exist on this broker
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "ACTIVE", agent, 40)
    assert launcher.launch_symbols == ["EURUSDm", "EURUSD", "EURUSDz"]            # each failed attempt restarted on the next candidate
    w = agent.workers[term_id]
    assert w.ea_info["ok"] and w.ea_info["attempt"] == 3 and w.ea_info["chart_symbol"] == "EURUSDz"
    assert [a["outcome"] for a in w.attempts_log] == ["ea_not_attached", "ea_not_attached", "active"]
    assert SymbolCache(Path(os.environ["AGENT_HOME"]) / "symbol_cache.json").get("exness", "Exness-Trial") == "EURUSDz"
    assert not (tmp / "terminals" / term_id / "startup.ini").exists()            # password file removed after login
    assert not list((tmp / "diagnostics").glob("*"))                            # success leaves no failure bundle
    # earlier terminal processes were stopped before relaunch: never two sessions
    assert sum(1 for e in launcher.eas.values()) <= 1


def test_known_good_symbol_is_used_first_next_time(tmp_path):
    cache = SymbolCache(tmp_path / "c.json")
    cache.put("exness", "Exness-MT5Trial10", "EURUSDm")
    hist = tmp_path / "t" / "Bases" / "Exness-MT5Trial10" / "history"
    for name in ("XAUUSDm", "EURUSDm", "ZZZ"):
        (hist / name).mkdir(parents=True)
    assert discover_symbols(tmp_path / "t", "exness-mt5trial10")[:2] == ["EURUSDm", "XAUUSDm"]
    seq = chart_candidates(tmp_path / "t", "exness", "Exness-MT5Trial10", cache.get("exness", "Exness-MT5Trial10"))
    assert seq[0] == "EURUSDm" and seq[-1] is None and len(seq) <= 5 and len(set(seq)) == len(seq)
    assert chart_candidates(tmp_path / "x", "deriv", "S", None)[0] == "EURUSD"
    assert chart_candidates(tmp_path / "x", "unknownbroker", "S", None)[:2] == ["EURUSD", "GBPUSD"]


def test_every_candidate_fails_gives_precise_failure_and_preserves_scrubbed_evidence(env):
    tc, sid, agent, launcher, tmp = env
    launcher.attach_symbols = set()                                  # EA never attaches, whatever the symbol
    launcher.journal_text = "Network '{login}': authorized on {server} through Access Point 1\nTerminal debug line password=" + PASSWORD + "\n"
    saved = tmp / "templates" / "MT5_exness" / "Config"
    saved.mkdir(parents=True)
    (saved / "accounts.dat").write_text("SAVED-ACCOUNT-OF-INSTALLER")
    (saved / "common.ini").write_text("[Common]\nLogin=999\nPassword=" + PASSWORD + "\n")
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    assert launcher.launch_symbols == ["EURUSDm", "EURUSD", "EURUSDz", "EURUSDc", None]       # four candidates + "no symbol" last resort
    assert "Symbol" not in launcher.configs[-1] and "Symbol=EURUSDm" in launcher.configs[0]
    user_msg = next(t for t in jobs() if "ACCOUNT CONNECTION FAILED" in t)
    admin_msg = next(t for t in jobs() if "LOGIN FAILED (diagnostics)" in t)
    assert "technical fault on our trading server" in user_msg and "not your login" in user_msg and "password" not in user_msg.lower().replace("trading password", "")
    assert "Cause: ea_not_attached" in admin_msg and "attempt 1: chart=EURUSDm -> ea_not_attached" in admin_msg and "attempt 5: chart=None" in admin_msg
    assert "VPS diagnostics bundle" in admin_msg and "mql_logs/" in admin_msg
    # the terminal folder is wiped after the failure was reported ...
    assert wait_for(lambda: run_sync(lambda s: s.get(TermRow, term_id).status, write=False) == "RELEASED", agent)
    assert not (tmp / "terminals" / term_id).exists()
    # ... but the evidence survives, without credentials
    bundles = list((tmp / "diagnostics").glob("*"))
    assert len(bundles) == 1, bundles
    b = bundles[0]
    report = json.loads((b / "report.json").read_text())
    assert report["error_class"] == "ea_not_attached" and report["requested_server"] == "Exness-Trial" and len(report["attempts"]) == 5
    assert report["bridge"] if "bridge" in report else report["evidence"]["bridge"]["in"].endswith("in")
    assert "REDACTED" in (b / "startup.redacted.ini").read_text() and "Expert=ForexExecutionAgent" in (b / "startup.redacted.ini").read_text()
    names = {f.name for f in b.rglob("*") if f.is_file()}
    assert "accounts.dat" not in " ".join(names) and "startup.ini" not in names
    assert any("Logs__20261212.log" in n or n.endswith(".log") for n in names)
    assert_no_secret(b, PASSWORD, "SAVED-ACCOUNT-OF-INSTALLER")


def test_ea_data_folder_mismatch_is_detected_by_the_handshake(env):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_data_path = r"C:\Users\Admin\AppData\Roaming\MetaQuotes\Terminal\ABC123"
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    admin = next(t for t in jobs() if "LOGIN FAILED (diagnostics)" in t)
    assert "Cause: ea_path_mismatch" in admin and "Roaming" in admin
    assert len(launcher.launched) == 1                                # a path problem is not retried with other symbols


def test_stale_compiled_ea_is_rejected(env):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_version = "1.1.0"
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    admin = next(t for t in jobs() if "LOGIN FAILED (diagnostics)" in t)
    assert "Cause: ea_version_mismatch" in admin and "prepare_terminal_template.ps1" in admin


def test_running_ea_with_unreadable_bridge_is_reported_as_bridge_silent(env):
    tc, sid, agent, launcher, tmp = env
    launcher.mute = True                                              # EA loaded and writes status.txt but never answers
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    assert "Cause: ea_bridge_silent" in next(t for t in jobs() if "LOGIN FAILED (diagnostics)" in t)
    assert len(launcher.launched) == 1


def test_terminal_that_keeps_exiting_reports_its_exit_code_and_preserves_logs(env):
    tc, sid, agent, launcher, tmp = env
    launcher.exit_code = 3221225477
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    admin = next(t for t in jobs() if "LOGIN FAILED (diagnostics)" in t)
    assert "Cause: terminal_exited" in admin and "3221225477" in admin
    assert len(launcher.launched) == 4                                # first start + max_start_failures retries
    assert json.loads(next((tmp / "diagnostics").glob("*/report.json")).read_text())["process"]["exit_code"] == 3221225477


def test_clear_credential_failure_still_wins_over_attach_logic(env):
    tc, sid, agent, launcher, tmp = env
    launcher.attach_symbols = set()
    launcher.journal_text = "Network '{login}': authorization on {server} failed (Invalid account)\n"
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "REVOKED", agent, 40)
    assert "Cause: invalid_credentials" in next(t for t in jobs() if "LOGIN FAILED (diagnostics)" in t)
    assert len(launcher.launched) == 1


# ------------------------------------------------------------------ cleanup behaviour
def test_normal_disconnect_wipes_without_creating_failure_bundles(env):
    tc, sid, agent, launcher, tmp = env
    acct_id, term_id = link_account(sid, password=PASSWORD)
    assert wait_for(lambda: status(acct_id) == "ACTIVE", agent)
    run_sync(lambda s: accounts.disconnect_account(s, s.get(TradingAccount, acct_id)))
    assert wait_for(lambda: run_sync(lambda s: s.get(TermRow, term_id).status, write=False) == "RELEASED", agent)
    assert not (tmp / "terminals" / term_id).exists() and not list((tmp / "diagnostics").glob("*"))


def test_wipe_requested_before_the_terminal_ever_worked_preserves_evidence_first(env, monkeypatch):
    tc, sid, agent, launcher, tmp = env
    launcher.accept_password = "other"                                # login never authorises: stays STARTING
    monkeypatch.setattr(worker_mod, "ATTACH_TIMEOUT", 600)
    acct_id, term_id = link_account(sid, password=PASSWORD)
    for _ in range(6):
        agent.cycle(); time.sleep(0.05)
    run_sync(lambda s: accounts.disconnect_account(s, s.get(TradingAccount, acct_id)))      # user cancels mid-startup
    assert wait_for(lambda: run_sync(lambda s: s.get(TermRow, term_id).status, write=False) == "RELEASED", agent)
    assert not (tmp / "terminals" / term_id).exists()
    bundle = next((tmp / "diagnostics").glob("*wiped_before_success"))
    assert_no_secret(bundle, PASSWORD)


def test_wipe_without_a_worker_after_agent_restart_keeps_a_redacted_bundle(env):
    tc, sid, agent, launcher, tmp = env
    inst = TerminalInstance(agent.cfg.terminals_root, agent.cfg.templates_root, "orphan-terminal-1", "MT5", "exness")
    (tmp / "templates" / "MT5_exness" / "terminal64.exe").write_text("x")
    inst.provision()
    inst.write_startup_config("12345678", PASSWORD, "Exness-Trial")
    (inst.dir / "Logs").mkdir(exist_ok=True)
    (inst.dir / "Logs" / "20261212.log").write_text("login attempt password=" + PASSWORD)
    agent._wipe_without_worker("orphan-terminal-1", "MT5")
    assert not inst.dir.exists()
    b = next((tmp / "diagnostics").glob("*wiped_without_worker"))
    assert "REDACTED" in (b / "startup.redacted.ini").read_text()
    assert_no_secret(b, PASSWORD)


# ------------------------------------------------------------------ backend gate
def test_backend_does_not_mark_active_without_a_verified_ea_handshake():
    def setup(s):
        srv = make_server(s, cap=1)
        srv.agent_version = "1.1.0"
        u = make_user(s, 1)
        p, t = accounts.begin_link(s, u, "MT5", "exness")
        acct = accounts.submit_credentials(s, u, p.id, "12345678", "Exness-Trial", "pw")
        return srv.id, t.id, acct.id
    sid, tid, aid = run_sync(setup)
    rep = {"terminal_id": tid, "status": "ACTIVE", "account": {"balance": 1, "equity": 1, "is_demo": True, "server": "Exness-Trial"}}
    run_sync(lambda s: process_sync(s, s.get(VpsServer, sid), {"terminals": [rep]}))
    assert status(aid) == "CONNECTING"                                           # EA not proven yet
    run_sync(lambda s: process_sync(s, s.get(VpsServer, sid), {"terminals": [{**rep, "ea": {"ok": False}}]}))
    assert status(aid) == "CONNECTING"
    run_sync(lambda s: process_sync(s, s.get(VpsServer, sid), {"terminals": [{**rep, "ea": {"ok": True, "version": "1.1.0", "chart_symbol": "EURUSDm", "attempt": 2}}]}))
    assert status(aid) == "ACTIVE"


def test_legacy_agents_without_handshake_keep_working():
    def setup(s):
        srv = make_server(s, cap=1)
        srv.agent_version = "1.0.0"
        u = make_user(s, 1)
        p, t = accounts.begin_link(s, u, "MT5", "exness")
        return srv.id, t.id, accounts.submit_credentials(s, u, p.id, "12345678", "Exness-Trial", "pw").id
    sid, tid, aid = run_sync(setup)
    run_sync(lambda s: process_sync(s, s.get(VpsServer, sid), {"terminals": [{"terminal_id": tid, "status": "ACTIVE", "account": {"balance": 1, "equity": 1, "is_demo": True}}]}))
    assert status(aid) == "ACTIVE"


# ------------------------------------------------------------------ diagnostics unit tests
def test_scrubbing_verification_and_pruning(tmp_path):
    assert dg.scrub_text("a Password=hunter2 b hunter2 c", ["hunter2"]) == "a Password=***REDACTED*** b ***REDACTED*** c"
    assert "REDACTED" in dg.scrub_text("password = abc", [])
    b = tmp_path / "bundle"
    b.mkdir()
    (b / "ok.txt").write_text("fine")
    (b / "leak.txt").write_bytes("xx hunter2 yy".encode("utf-16-le"))
    assert [f.name for f in dg.verify_no_secrets(b, ["hunter2"])] == ["leak.txt"]
    root = tmp_path / "out"
    for i in range(12):
        (root / f"2026010{i:02d}T000000Z_x").mkdir(parents=True)
    dg.prune(root, max_keep=5)
    assert len(list(root.iterdir())) == 5


def test_status_file_and_path_normalisation(tmp_path):
    files = tmp_path / "MQL5" / "Files"
    (files / "bridge").mkdir(parents=True)
    (files / "bridge" / "status.txt").write_text("ea_version=1.1.0\nstate=running\ndata_path=C:\\T\\abc\n")
    st = dg.read_ea_status(files)
    assert st["ea_version"] == "1.1.0" and float(st["_age"]) < 5
    assert dg.norm_path("C:\\T\\abc\\") == dg.norm_path("c:/t/ABC")
    assert dg.read_ea_status(tmp_path / "nowhere") is None
    assert version_ge("1.1.0", "1.1.0") and version_ge("1.2", "1.1.0") and not version_ge("1.0.9", "1.1.0") and not version_ge("", "1.1.0")


def test_mql_log_classification():
    ok = jr.classify_ea("2026.12.12 Experts ForexExecutionAgent (EURUSDm,M1) loaded successfully\nFEA init ok version=1.1.0")
    assert ok["loaded"] and not ok["failed"]
    bad = jr.classify_ea("Experts cannot load ForexExecutionAgent [code 127]\nunrelated line")
    assert bad["failed"] and not bad["loaded"] and len(bad["lines"]) == 1
    assert jr.classify_ea("nothing about us")["lines"] == []


def test_startup_config_without_symbol_and_redaction(tmp_path):
    t = TerminalInstance(str(tmp_path / "t"), str(tmp_path / "tpl"), "tid", "MT5", "exness")
    (tmp_path / "tpl" / "MT5_exness").mkdir(parents=True)
    (tmp_path / "tpl" / "MT5_exness" / "terminal64.exe").write_text("x")
    t.provision()
    t.write_startup_config("1", PASSWORD, "S", chart_symbol=None)
    text = t.config_path.read_text()
    assert "Expert=ForexExecutionAgent" in text and "Symbol=" not in text and "Period=" not in text and "AllowLiveTrading=1" in text
    assert PASSWORD not in t.redacted_config() and "REDACTED" in t.redacted_config()


def test_ea_sources_are_in_sync_with_the_agent_and_structurally_sane():
    from agent import EXPECTED_EA_VERSION
    import re
    for rel, mql in (("mt5/ForexExecutionAgent.mq5", "MQL5"), ("mt4/ForexExecutionAgent.mq4", "MQL4")):
        src = (ROOT / rel).read_text()
        assert f'#define EA_VERSION "{EXPECTED_EA_VERSION}"' in src
        for needle in ("EventSetMillisecondTimer", "void OnTimer", "ProcessRequests();", "FolderCreate(\"bridge\\\\in\")", "WriteStatus(\"running\")",
                       'Out("ea_version", EA_VERSION)', 'Out("data_path", DataPath())', 'Print("FEA init ok', "INIT_FAILED", f'#define MQLDIR "{mql}"'):
            assert needle in src, (rel, needle)
        code = re.sub(r'//[^\n]*', '', re.sub(r'"(\\.|[^"\\])*"', '""', src))
        assert code.count("{") == code.count("}") and code.count("(") == code.count(")") and code.count("[") == code.count("]"), rel


# ------------------------------------------------------------------ the read-only probe
def probe_cfg(tmp):
    return AgentConfig(backend_url="https://x", server_id="s", agent_secret="x", terminals_root=str(tmp / "pt"), templates_root=str(tmp / "templates"),
                       diagnostics_root=str(tmp / "probe_diag"))


def test_probe_success_is_read_only_wipes_and_leaves_a_clean_bundle(env):
    tc, sid, agent, launcher, tmp = env
    lines = []
    code = run_probe(probe_cfg(tmp), "MT5", "exness", "12345678", "Exness-MT5Trial10", PASSWORD, timeout=20, out=lines.append, poll=0.05,
                     launcher=launcher, symbol_cache_path=tmp / "pc.json")
    text = "\n".join(lines)
    assert code == 0 and "RESULT: OK" in text and "EA handshake OK" in text and "demo=True" in text
    assert PASSWORD not in text and "12345678" not in text and "no orders will be sent" in text
    assert all(e.orders_sent == 0 for e in launcher.eas.values())
    assert not list((tmp / "pt").glob("*"))                          # terminal folder wiped
    bundle = next((tmp / "probe_diag").glob("*probe_ok"))
    assert_no_secret(bundle, PASSWORD)


def test_probe_refuses_to_continue_on_a_real_account(env):
    tc, sid, agent, launcher, tmp = env
    launcher.ea_kw["demo"] = False
    lines = []
    code = run_probe(probe_cfg(tmp), "MT5", "exness", "25679523", "Exness-MT5Real", PASSWORD, timeout=20, out=lines.append, poll=0.05,
                     launcher=launcher, symbol_cache_path=tmp / "pc.json")
    assert code == 3 and "NOT a demo account" in "\n".join(lines)
    assert all(e.orders_sent == 0 for e in launcher.eas.values())


def test_probe_failure_reports_the_class_and_keeps_the_bundle(env):
    tc, sid, agent, launcher, tmp = env
    launcher.attach_symbols = set()
    lines = []
    code = run_probe(probe_cfg(tmp), "MT5", "exness", "12345678", "Exness-MT5Trial10", PASSWORD, timeout=30, out=lines.append, poll=0.05,
                     launcher=launcher, symbol_cache_path=tmp / "pc.json")
    text = "\n".join(lines)
    assert code == 2 and "class=ea_not_attached" in text and "Diagnostics bundle" in text
    assert_no_secret(next((tmp / "probe_diag").glob("*")), PASSWORD)


def test_read_only_worker_refuses_trading_commands(env):
    tc, sid, agent, launcher, tmp = env
    from agent.worker import TerminalWorker
    inst = TerminalInstance(str(tmp / "r"), str(tmp / "templates"), "ro", "MT5", "exness")
    w = TerminalWorker(inst, "probe", lambda: None, read_only=True)
    out = w._execute({"command_id": "c1", "kind": "OPEN", "terminal_id": "ro", "account_id": "probe", "expires_at": "2099-01-01T00:00:00"})
    assert out["ok"] is False and "read-only" in out["error"]
