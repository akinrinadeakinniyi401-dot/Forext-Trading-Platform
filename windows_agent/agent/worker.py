"""One worker thread per terminal: runs the terminal, proves the Expert Advisor is attached and talking to us, talks to it
over the file bridge, executes commands and keeps the latest state for the next backend sync.

Launch lifecycle (the part that used to fail silently):
  1. fetch credentials, copy the template, choose candidate startup-chart symbols (cached > Bases history > broker defaults)
  2. launch the terminal with [StartUp] Expert=ForexExecutionAgent on candidate #1
  3. the EA must answer a PING within ATTACH_TIMEOUT, and its handshake (version + data path) must match THIS terminal folder
     - if it does not answer and the logs show it never loaded -> restart on the next candidate symbol (the chart cannot open
       when the symbol does not exist on the broker, so the EA never attaches)
  4. only after the handshake, a matching login and real account data is the terminal reported ACTIVE
  5. every failure writes a scrubbed diagnostics bundle BEFORE anything is wiped
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import EXPECTED_EA_VERSION
from . import diagnostics as dg
from . import journal as jr
from .bridge import Bridge, BridgeError, BridgeTimeout
from .terminal_manager import SymbolCache, TerminalError, TerminalInstance, chart_candidates

log = logging.getLogger("agent.worker")

ATTACH_TIMEOUT = 75           # seconds after launch for the EA to answer PING before the attempt is judged "EA not attached"
START_TIMEOUT_NO_LOGIN = 150  # seconds with no authorised account and no clear journal evidence => give up
START_TIMEOUT_UNREACHABLE = 60  # ...or when the journal shows the server cannot be reached
BRIDGE_SELFTEST_AFTER = 15     # seconds of PING silence (with a live EA status file) before running the bridge self-test
MAX_ATTEMPTS = 5              # startup-chart symbol attempts (the last one omits Symbol/Period)
STATE_EVERY, RATES_EVERY, HISTORY_EVERY = 3.0, 5.0, 30.0


def _f(v: Any, d: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def version_ge(have: str, need: str) -> bool:
    def parts(v: str) -> tuple:
        return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3]) or (0,)
    return parts(have) >= parts(need)


class TerminalWorker(threading.Thread):
    def __init__(self, terminal: TerminalInstance, account_id: str, get_credentials: Callable[[], Optional[dict]],
                 max_start_failures: int = 3, diag_root: Optional[Path] = None, symbol_cache: Optional[SymbolCache] = None,
                 read_only: bool = False):
        super().__init__(daemon=True, name=f"term-{terminal.terminal_id[:8]}")
        self.terminal, self.account_id = terminal, account_id
        self.get_credentials = get_credentials
        self.max_start_failures = max_start_failures
        self.diag_root = Path(diag_root) if diag_root else None
        self.symbol_cache = symbol_cache
        self.read_only = read_only                   # probe mode: never place/modify/close anything
        self.status = "STARTING"
        self.error = ""
        self.expected_login: Optional[str] = None
        self.bridge: Optional[Bridge] = None
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._cmds: deque = deque()
        self._seen: deque = deque(maxlen=2000)
        self._results: list[dict] = []
        self._state: dict[str, Any] = {}
        self._subs: dict[str, Any] = {}
        self._want_symbols = False
        self._t_state = self._t_rates = self._t_hist = self._t_spec = 0.0
        self._had_active = False
        self._wipe = False
        self.requested_server = ""
        self.actual_server = ""
        self.diag: dict = {}
        self.error_class = ""
        self.journal = jr.Journal(terminal.dir, terminal.platform)
        self.mql_journal = jr.Journal(terminal.dir, terminal.platform, "mql")
        self._t_diag = 0.0
        # launch bookkeeping
        self._creds: Optional[dict] = None           # held in memory only until ACTIVE / failure
        self._secrets: list[str] = []
        self.candidates: list[Optional[str]] = []
        self.attempt = 0
        self.attempts_log: list[dict] = []
        self.ea_info: dict = {}
        self.ea_evidence: dict = {}
        self.diag_path = ""
        self.working_symbol: Optional[str] = None
        self._exits = 0
        self.bridge_selftest: dict = {}

    # ------------------------------------------------------------- external API (agent thread)
    def set_subscriptions(self, subs: dict[str, Any]) -> None:
        with self._lock:
            self._subs = subs or {}
            if subs and subs.get("want_symbols"):
                self._want_symbols = True

    def submit(self, cmd: dict) -> None:
        cid = cmd.get("command_id")
        with self._lock:
            if cid in self._seen:
                return
            self._seen.append(cid)
            self._cmds.append(cmd)

    def drain(self) -> tuple[dict, list[dict]]:
        with self._lock:
            report = {"terminal_id": self.terminal.terminal_id, "status": self.status, "error": self.error,
                      "error_class": self.error_class, "requested_server": self.requested_server, "diag": self.diag,
                      "ea": self.ea_info, "diag_path": self.diag_path, "attempts": self.attempts_log[-6:], **self._state}
            self._state = {}
            results, self._results = self._results, []
        return report, results

    def request_stop(self, wipe: bool = False) -> None:
        self._wipe = wipe
        self._stop_evt.set()

    # ------------------------------------------------------------- lifecycle
    def run(self) -> None:
        try:
            self._launch()
            while not self._stop_evt.is_set():
                try:
                    self._process_commands()
                    self._tick()
                except BridgeTimeout:
                    pass
                except Exception as exc:  # noqa: BLE001
                    log.warning("worker %s error: %s", self.terminal.terminal_id[:8], type(exc).__name__)
                time.sleep(0.3)
        finally:
            if self._wipe and not self._had_active and not self.diag_path:
                self.terminal.stop()                              # a session that never worked must not vanish without evidence
                self._archive("wiped_before_success")
            self.terminal.stop(wipe=self._wipe)
            self._creds, self._secrets = None, []
            with self._lock:
                self.status = "STOPPED"

    def _launch(self) -> bool:
        """First launch (fetch credentials, choose candidate symbols) or relaunch after the terminal died while ACTIVE."""
        try:
            if self._creds is None:
                creds = self.get_credentials()
                if not creds:
                    self._set("ERROR", "credentials unavailable")
                    return False
                self._creds = creds
                self._secrets = [str(creds["password"])]
                self.expected_login, self.requested_server = str(creds["login"]), str(creds["server"])
                self.terminal.provision()
                if not self.candidates:
                    cached = self.symbol_cache.get(self.terminal.broker, self.requested_server) if self.symbol_cache else None
                    self.candidates = chart_candidates(self.terminal.dir, self.terminal.broker, self.requested_server, self.working_symbol or cached, MAX_ATTEMPTS)
            return self._start_attempt()
        except TerminalError as exc:
            self._fail("template_missing" if "template" in str(exc).lower() else "terminal_exited", str(exc)[:200])
            return False

    def _start_attempt(self) -> bool:
        c = self._creds
        symbol = self.candidates[self.attempt] if self.attempt < len(self.candidates) else None
        self.terminal.provision()                  # copy the template first, THEN remember existing journal sizes
        self.journal.mark()
        self.mql_journal.mark()
        files = self.terminal.files_dir
        for stale in (files / "bridge" / "status.txt",):
            try:
                stale.unlink()
            except OSError:
                pass
        for d in ("in", "out"):
            for f in (files / "bridge" / d).glob("*"):
                try:
                    f.unlink()
                except OSError:
                    pass
        log.info("launching terminal %s platform=%s attempt=%d/%d chart_symbol=%s requested_server=%s login=%s",
                 self.terminal.terminal_id[:8], self.terminal.platform, self.attempt + 1, len(self.candidates), symbol,
                 self.requested_server, "****" + (self.expected_login or "????")[-4:])
        self.terminal.start(c["login"], c["password"], c["server"], chart_symbol=symbol)
        self.bridge = Bridge(files)
        self.attempts_log.append({"attempt": self.attempt + 1, "chart_symbol": symbol, "started_utc": datetime.now(timezone.utc).strftime("%H:%M:%S"),
                                  "pid": self.terminal.pid, "outcome": "running"})
        with self._lock:
            self.error_class = ""
        self._set("STARTING")
        return True

    # ------------------------------------------------------------- evidence / failure
    def _refresh_evidence(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._t_diag < 5:
            return
        self._t_diag = now
        try:
            j = jr.classify(self.journal.read_new(), self.expected_login)
            ea = jr.classify_ea(self.mql_journal.read_new())
            facts = dg.process_facts(self.terminal)
            status_file = dg.read_ea_status(self.terminal.files_dir)
        except Exception:  # noqa: BLE001 - diagnostics must never break the worker
            return
        lines = list(j["lines"]) + [f"[EA log] {l}" for l in ea["lines"]]
        bridge_log = self.bridge.ea_log_tail(8) if self.bridge else []
        lines += [f"[EA bridge log] {l}" for l in bridge_log]
        if self.bridge_selftest:
            lines.append(f"[bridge self-test] verdict={self.bridge_selftest.get('verdict')} transport={self.bridge_selftest.get('transport_after')}")
        if facts.get("terminal_session") == 0:
            lines.append("WARNING: the terminal runs in Windows session 0 (non-interactive): charts/EAs may not start. Run the agent in a logged-in desktop session.")
        with self._lock:
            self.ea_evidence = {"journal": j, "mql": ea, "ea_status_file": status_file, "process": facts, "ea_bridge_log": bridge_log,
                                "bridge_selftest": self.bridge_selftest,
                                "bridge": {"files_dir": str(self.terminal.files_dir), "in": str(self.bridge.inbox) if self.bridge else None,
                                           "out": str(self.bridge.outbox) if self.bridge else None}}
            self.diag = {**j, "lines": lines[-12:], "requested_server": self.requested_server}

    def _note_attempt(self, outcome: str) -> None:
        if self.attempts_log:
            ev = self.ea_evidence
            self.attempts_log[-1].update({"outcome": outcome, "ended_after_s": round(time.time() - self.terminal.launched_at, 1),
                                          "exit_code": self.terminal.exit_code(), "journal_class": (ev.get("journal") or {}).get("class"),
                                          "ea_loaded": (ev.get("mql") or {}).get("loaded"), "ea_status_file": bool(ev.get("ea_status_file"))})

    def _archive(self, label: str) -> None:
        if self.diag_root is None or self.diag_path:
            return
        report = {"error_class": self.error_class or label, "reason": self.error, "platform": self.terminal.platform, "broker": self.terminal.broker,
                  "requested_server": self.requested_server, "login_masked": "****" + (self.expected_login or "????")[-4:],
                  "candidates": self.candidates, "attempts": self.attempts_log, "ea_handshake": self.ea_info, "evidence": self.ea_evidence,
                  "process": dg.process_facts(self.terminal), "had_active": self._had_active}
        self.diag_path = str(dg.archive_failure(self.terminal, report, self._secrets, self.diag_root, label))
        log.warning("diagnostics bundle written: %s", self.diag_path)

    def archive_now(self, label: str, extra_secrets: Optional[list[str]] = None) -> str:
        """Write a diagnostics bundle on demand (probe command). Returns its path."""
        self.diag_path = ""
        self._secrets = list(self._secrets) + list(extra_secrets or [])
        self._refresh_evidence(force=True)
        self._archive(label)
        return self.diag_path

    def _fail(self, cls: str, why: str) -> None:
        self._refresh_evidence(force=True)
        with self._lock:
            self.error_class = cls
        self._note_attempt(cls)
        log.warning("terminal %s FAILED class=%s requested_server=%s reason=%s evidence=%s", self.terminal.terminal_id[:8], cls,
                    self.requested_server, why, " | ".join(self.diag.get("lines", [])[-4:]))
        self._set("AUTH_FAILED", why)            # status name kept for backend compatibility; error_class says what really happened
        self.terminal.stop(graceful=True)        # ask MetaTrader to close first so its logs are flushed; force-kill only if it does not
        self._archive(cls)                       # preserve evidence BEFORE the config and any wipe
        self.terminal.remove_startup_config()
        self._creds, self._secrets = None, []

    def _set(self, status: str, error: str = "") -> None:
        with self._lock:
            self.status, self.error = status, error

    # ------------------------------------------------------------- periodic work
    def _tick(self) -> None:
        if self.status in ("AUTH_FAILED", "ERROR") and not self.terminal.is_running():
            return
        if not self.terminal.is_running():
            self._on_terminal_exit()
            return
        if self.bridge is None or self.status == "AUTH_FAILED":
            return
        since = time.time() - self.terminal.launched_at
        # The EA rewrites bridge/status.txt every second. If it is absent/stale the EA is not running, so do not block on a long PING.
        st = dg.read_ea_status(self.terminal.files_dir)
        ea_seen = st is not None and _f(st.get("_age"), 999) < 10
        try:
            ping = self.bridge.ping(timeout=3.0 if (ea_seen or self._had_active) else 0.6)
        except BridgeTimeout:
            self._ea_silent(since)
            return
        if not self._handshake(ping, since):
            return
        login = str(ping.get("login", "0"))
        connected = ping.get("connected") == "1"
        self.actual_server = ping.get("server", "")
        if login == "0":
            self._refresh_evidence()
            cls = self.diag.get("class", jr.UNKNOWN)
            if self._had_active:
                return
            if cls == jr.INVALID or cls == jr.BLOCKED:
                self._fail(cls, "the broker refused this account")                     # explicit evidence: fail at once
            elif cls == jr.UNREACHABLE and since > START_TIMEOUT_UNREACHABLE:
                self._fail(cls, "the broker server could not be reached from the VPS terminal")
            elif since > START_TIMEOUT_NO_LOGIN:
                self._fail(cls if cls != jr.CONNECTED else jr.UNKNOWN, "the terminal never reported a login result")
            return
        if self.expected_login and login != self.expected_login:
            self._set("ERROR", "terminal logged into an unexpected account")
            return
        if not connected:
            if self._had_active:
                self._set("DISCONNECTED", "broker connection lost")
            return
        self.diag = {}
        if self.status != "ACTIVE":
            # Report ACTIVE only together with a verified EA handshake AND real account data (balance/equity/demo flag).
            self._t_state = 0.0
            self._collect()
            with self._lock:
                have_account = "account" in self._state
            if not have_account:
                return
            self._set("ACTIVE")
            self._had_active = True
            self._exits = 0
            self.working_symbol = self.candidates[self.attempt] if self.attempt < len(self.candidates) else None
            if self.symbol_cache and self.working_symbol:
                self.symbol_cache.put(self.terminal.broker, self.requested_server, self.working_symbol)
            self._note_attempt("active")
            log.info("terminal %s ACTIVE: EA handshake ok (version=%s chart=%s attempt=%d), login verified on %s", self.terminal.terminal_id[:8],
                     self.ea_info.get("version"), self.ea_info.get("chart_symbol"), self.attempt + 1, self.actual_server)
            self.terminal.remove_startup_config()
            self._creds, self._secrets = None, []        # the password is no longer needed in memory
            return
        self._collect()

    def _handshake(self, ping: dict, since: float) -> bool:
        """The EA answered. Verify it is the right EA, in the right folder, before trusting it with anything."""
        version = ping.get("ea_version", "")
        data_path = ping.get("data_path", "")
        if not version_ge(version, EXPECTED_EA_VERSION):
            self._fail("ea_version_mismatch", f"the EA in the template reports version '{version or 'unknown'}', expected {EXPECTED_EA_VERSION}: recompile it (prepare_terminal_template.ps1)")
            return False
        if data_path and dg.norm_path(data_path) != dg.norm_path(str(self.terminal.dir)):
            self._fail("ea_path_mismatch", f"the EA uses data folder '{data_path}' but the agent expects '{self.terminal.dir}'")
            return False
        st = dg.read_ea_status(self.terminal.files_dir) or {}
        if st.get("portable") == "0":
            self._fail("ea_not_portable", f"MetaTrader is NOT running in portable mode (data folder '{data_path}' differs from the terminal folder); "
                                          "the /portable switch was ignored")
            return False
        if not self.ea_info.get("ok"):
            self.ea_info = {"ok": True, "version": version, "data_path": data_path, "expected_path": str(self.terminal.dir),
                            "portable": st.get("portable") == "1", "bridge_transport": self.bridge.transport,
                            "chart_symbol": ping.get("chart_symbol", ""), "attempt": self.attempt + 1, "answered_after_s": round(since, 1),
                            "trade_allowed": ping.get("trade_allowed") == "1", "bridge_in": str(self.bridge.inbox), "bridge_out": str(self.bridge.outbox)}
        return True

    def _ea_silent(self, since: float) -> None:
        """No PING answer. Decide from evidence - never just 'wait longer'."""
        self._refresh_evidence()
        if self._had_active:                       # a running, previously healthy EA stopped answering: report, keep trying
            if since > ATTACH_TIMEOUT:
                self._set("ERROR", "Expert Advisor stopped responding")
            return
        ev = self.ea_evidence or {}
        jcls = (ev.get("journal") or {}).get("class", jr.UNKNOWN)
        if jcls in (jr.INVALID, jr.BLOCKED):
            self._fail(jcls, "the broker refused this account")
            return
        if jcls == jr.UNREACHABLE and since > START_TIMEOUT_UNREACHABLE:
            self._fail(jcls, "the broker server could not be reached from the VPS terminal")
            return
        if since < ATTACH_TIMEOUT:
            return
        status_file = ev.get("ea_status_file")
        ea_alive = bool(status_file) or bool((ev.get("mql") or {}).get("loaded"))
        if ea_alive and not self.bridge_selftest and since > BRIDGE_SELFTEST_AFTER and self.bridge is not None:
            self._run_bridge_selftest()
            if self.bridge_selftest.get("verdict") in ("ok", "slots_ok"):
                return                                   # the next tick's PING will now succeed (possibly on the slot transport)
        if status_file and status_file.get("data_path") and dg.norm_path(status_file["data_path"]) != dg.norm_path(str(self.terminal.dir)):
            self._fail("ea_path_mismatch", f"the EA writes under '{status_file['data_path']}' but the agent expects '{self.terminal.dir}'")
            return
        if ea_alive:
            if not self.bridge_selftest and self.bridge is not None:
                self._run_bridge_selftest()
            self._fail(*self._bridge_failure())
            return
        stray = dg.find_stray_data_folders()
        if stray:
            self._fail("ea_not_portable", "the EA is writing to a different MetaTrader data folder (the /portable switch was ignored): "
                                          + "; ".join(s["status_file"] for s in stray))
            return
        # The EA never attached to a chart: usually the startup-chart symbol does not exist on this broker.
        self._note_attempt("ea_not_attached")
        if self.attempt + 1 < len(self.candidates):
            log.warning("terminal %s: EA not attached with chart symbol %r; trying the next candidate", self.terminal.terminal_id[:8],
                        self.candidates[self.attempt])
            self.attempt += 1
            self.terminal.stop()
            self._start_attempt()
        else:
            self._fail("ea_not_attached", f"the Expert Advisor never attached after {len(self.candidates)} startup-chart attempts "
                                          f"({', '.join(str(c) for c in self.candidates)})")

    def _run_bridge_selftest(self) -> None:
        """Probe + PING + slot-transport check. The result is kept as evidence and drives the failure class."""
        try:
            self.bridge_selftest = self.bridge.selftest()
        except Exception as exc:  # noqa: BLE001
            self.bridge_selftest = {"verdict": "selftest_error", "error": type(exc).__name__}
        v = self.bridge_selftest.get("verdict")
        log.warning("terminal %s bridge self-test verdict=%s transport=%s probe=%s", self.terminal.terminal_id[:8], v,
                    self.bridge_selftest.get("transport_after"), {k: (self.bridge_selftest.get("probe") or {}).get(k)
                                                                  for k in ("find_err", "found_count", "open_fail_total", "last_open_err", "in_listing")})
        if v == "slots_ok":
            log.warning("terminal %s: directory enumeration inside MetaTrader does not work on this machine; using the slot transport", self.terminal.terminal_id[:8])
        self._refresh_evidence(force=True)

    def _bridge_failure(self) -> tuple[str, str]:
        """Precise class + reason from the bridge self-test (never just 'silent')."""
        st, probe = self.bridge_selftest, (self.bridge_selftest.get("probe") or {})
        if st.get("verdict") == "request_path_failed":
            return ("ea_bridge_request_failed",
                    f"the EA answers the probe but cannot service requests: it sees {probe.get('found_count')} request file(s) "
                    f"(find_err={probe.get('find_err')}), open_fail_total={probe.get('open_fail_total')}, last_open_err={probe.get('last_open_err')} "
                    f"on '{probe.get('last_open_name')}', in-folder listing: {probe.get('in_listing')}")
        if st.get("verdict") == "ea_not_servicing_bridge":
            return ("ea_bridge_silent", "the EA is running (status file updates) but does not answer even the fixed-name probe: "
                                        f"it is not reading '{self.bridge.base if self.bridge else '?'}'")
        return ("ea_bridge_silent", "the EA is running but the agent received no response "
                                    f"(agent watches {self.bridge.inbox if self.bridge else '?'})")

    def _on_terminal_exit(self) -> None:
        code = self.terminal.exit_code()
        self._exits += 1
        self._refresh_evidence(force=True)
        self._note_attempt("terminal_exited")
        if self._exits > self.max_start_failures:
            self._fail("terminal_exited", f"the terminal process keeps exiting (last exit code {code})")
            return
        self._set("STARTING", f"terminal exited (code {code}); restarting")
        time.sleep(min(2 ** self._exits, 10))
        self._launch()

    def _collect(self) -> None:
        now = time.time()
        b = self.bridge
        if now - self._t_state >= STATE_EVERY:
            self._t_state = now
            acct = b.request("ACCOUNT", timeout=5)
            pos = b.request("POSITIONS", timeout=8)
            upd: dict[str, Any] = {}
            if acct["ok"]:
                upd["account"] = {"login": acct.get("login"), "server": acct.get("server"), "requested_server": self.requested_server, "balance": _f(acct.get("balance")),
                                  "equity": _f(acct.get("equity")), "margin": _f(acct.get("margin")),
                                  "free_margin": _f(acct.get("free_margin")), "currency": acct.get("currency"),
                                  "leverage": int(_f(acct.get("leverage"))), "is_demo": acct.get("is_demo") == "1",
                                  "margin_mode": acct.get("margin_mode", "HEDGING"), "trade_allowed": acct.get("trade_allowed") == "1"}
            if pos["ok"]:
                upd["positions"] = [dict(zip(("ticket", "symbol", "direction", "volume", "open_price", "sl", "tp", "open_time",
                                              "profit", "swap", "commission", "magic", "comment"), r)) for r in pos["rows"]]
                for p in upd["positions"]:
                    for k in ("volume", "open_price", "sl", "tp", "open_time", "profit", "swap", "commission"):
                        p[k] = _f(p.get(k))
                    p["magic"] = int(_f(p.get("magic")))
            with self._lock:
                self._state.update(upd)
        with self._lock:
            subs, want = dict(self._subs), self._want_symbols
        if want:
            res = b.request("SYMBOLS", timeout=30)
            if res["ok"]:
                with self._lock:
                    self._state["symbols"] = self._parse_symbols(res["rows"])
                    self._want_symbols = False
        if now - self._t_spec >= 60 and subs.get("ticks"):
            self._t_spec = now
            res = b.request("SPEC", {"symbols": ",".join(subs["ticks"])}, timeout=30)   # selects symbols; gives margin data
            if res["ok"] and res["rows"]:
                with self._lock:
                    self._state["symbols"] = self._state.get("symbols", []) + self._parse_symbols(res["rows"])
        if now - self._t_rates >= RATES_EVERY and subs.get("symbols"):
            self._t_rates = now
            rates, ticks = {}, {}
            for item in subs["symbols"]:
                for tf in item.get("timeframes", []):
                    r = b.request("RATES", {"symbol": item["symbol"], "tf": tf, "count": item.get("bars", 300)}, timeout=10)
                    if r["ok"] and r["rows"]:
                        rates[f"{item['symbol']}|{tf}"] = [[_f(x) for x in row] for row in r["rows"]]
            syms = ",".join(subs.get("ticks", []))
            if syms:
                t = b.request("TICKS", {"symbols": syms}, timeout=5)
                for row in t["rows"] if t["ok"] else []:
                    ticks[row[0]] = {"bid": _f(row[1]), "ask": _f(row[2])}
            with self._lock:
                self._state.setdefault("rates", {}).update(rates)
                self._state.setdefault("ticks", {}).update(ticks)
        if now - self._t_hist >= HISTORY_EVERY:
            self._t_hist = now
            h = b.request("HISTORY", {"from": int(now - 3 * 86400)}, timeout=15)
            if h["ok"]:
                keys = ("ticket", "symbol", "direction", "volume", "open_price", "close_price", "open_time", "close_time",
                        "profit", "swap", "commission", "magic", "comment")
                rows = []
                for r in h["rows"]:
                    d = dict(zip(keys, r))
                    for k in ("volume", "open_price", "close_price", "open_time", "close_time", "profit", "swap", "commission"):
                        d[k] = _f(d.get(k))
                    d["magic"] = int(_f(d.get("magic")))
                    rows.append(d)
                with self._lock:
                    self._state["history"] = rows

    @staticmethod
    def _parse_symbols(rows: list) -> list[dict]:
        keys = ("name", "digits", "point", "tick_size", "tick_value", "contract_size", "min_lot", "max_lot", "lot_step",
                "stops_level", "margin_per_lot", "trade_allowed")
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            for k in keys[1:11]:
                d[k] = _f(d.get(k))
            d["digits"] = int(d["digits"])
            d["trade_allowed"] = d.get("trade_allowed") == "1"
            out.append(d)
        return out

    # ------------------------------------------------------------- commands
    def _process_commands(self) -> None:
        while True:
            with self._lock:
                cmd = self._cmds.popleft() if self._cmds else None
            if cmd is None:
                return
            res = self._execute(cmd)
            if res is not None:
                with self._lock:
                    self._results.append(res)

    def _execute(self, cmd: dict) -> Optional[dict]:
        cid = cmd["command_id"]
        if self.read_only and cmd.get("kind") != "LOOKUP":
            return {"command_id": cid, "ok": False, "error": "read-only probe: trading commands are disabled"}
        # Defence in depth: the command must target THIS terminal and account.
        if cmd.get("terminal_id") != self.terminal.terminal_id or cmd.get("account_id") != self.account_id:
            return {"command_id": cid, "ok": False, "error": "isolation check failed"}
        try:
            exp = datetime.fromisoformat(cmd["expires_at"]).replace(tzinfo=timezone.utc)
            if exp < datetime.now(timezone.utc) and cmd["kind"] != "LOOKUP":
                return {"command_id": cid, "ok": False, "error": "expired before execution"}
        except (KeyError, ValueError):
            return {"command_id": cid, "ok": False, "error": "bad expiry"}
        if self.status != "ACTIVE" or self.bridge is None:
            return {"command_id": cid, "ok": False, "error": f"terminal not active ({self.status})"}
        kind = cmd["kind"]
        try:
            if kind == "OPEN":
                r = self.bridge.request("OPEN", {"cmd_id": cid.replace("-", "")[:24], "symbol": cmd["symbol"], "dir": cmd["direction"],
                                                 "volume": cmd["volume"], "sl": cmd.get("sl") or 0, "tp": cmd.get("tp") or 0,
                                                 "magic": cmd["magic"], "comment": cmd["comment"], "deviation": cmd.get("deviation", 10)}, timeout=40)
            elif kind == "MODIFY":
                r = self.bridge.request("MODIFY", {"cmd_id": cid.replace("-", "")[:24], "ticket": cmd["ticket"], "symbol": cmd.get("symbol"),
                                                   "sl": cmd.get("sl") if cmd.get("sl") is not None else "", "tp": cmd.get("tp") if cmd.get("tp") is not None else ""}, timeout=20)
            elif kind in ("CLOSE", "PARTIAL_CLOSE"):
                r = self.bridge.request("CLOSE", {"cmd_id": cid.replace("-", "")[:24], "ticket": cmd["ticket"],
                                                  "volume": cmd["volume"] if kind == "PARTIAL_CLOSE" else 0, "deviation": 30}, timeout=40)
            elif kind == "LOOKUP":
                r = self.bridge.request("LOOKUP", {"comment": cmd.get("lookup_comment") or cmd["comment"]}, timeout=15)
            else:
                return {"command_id": cid, "ok": False, "error": f"unsupported command {kind}"}
        except BridgeTimeout:
            return None     # outcome unknown: report nothing, the backend will look the order up. Never guess.
        except BridgeError as exc:
            return {"command_id": cid, "ok": False, "error": str(exc)[:200]}
        out = {"command_id": cid, "ok": r["ok"], "error": r.get("error", ""), "retcode": r.get("retcode")}
        for k in ("ticket", "deal", "price", "volume", "sl", "tp"):
            if k in r:
                out[k] = r[k] if k in ("ticket", "deal") else _f(r[k])
        if kind == "LOOKUP":
            out["found"] = r.get("found") == "1"
            out["ok"] = r["ok"]
        return out
