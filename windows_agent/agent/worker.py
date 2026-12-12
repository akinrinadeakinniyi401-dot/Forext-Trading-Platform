"""One worker thread per terminal: runs the terminal, talks to its EA over the file bridge, executes commands
and keeps the latest state for the next backend sync."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import journal as jr
from .bridge import Bridge, BridgeError, BridgeTimeout
from .terminal_manager import TerminalError, TerminalInstance

log = logging.getLogger("agent.worker")

START_TIMEOUT_NO_EA = 150     # seconds before reporting "EA not responding"
START_TIMEOUT_NO_LOGIN = 150  # seconds with no authorised account and no clear journal evidence => give up
START_TIMEOUT_UNREACHABLE = 60  # ...or when the journal shows the server cannot be reached
STATE_EVERY, RATES_EVERY, HISTORY_EVERY = 3.0, 5.0, 30.0


def _f(v: Any, d: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


class TerminalWorker(threading.Thread):
    def __init__(self, terminal: TerminalInstance, account_id: str, get_credentials: Callable[[], Optional[dict]],
                 max_start_failures: int = 3):
        super().__init__(daemon=True, name=f"term-{terminal.terminal_id[:8]}")
        self.terminal, self.account_id = terminal, account_id
        self.get_credentials = get_credentials
        self.max_start_failures = max_start_failures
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
        self._failures = 0
        self._t_state = self._t_rates = self._t_hist = self._t_spec = 0.0
        self._had_active = False
        self._wipe = False
        self.requested_server = ""
        self.actual_server = ""
        self.diag: dict = {}
        self.error_class = ""
        self.journal = jr.Journal(terminal.dir, terminal.platform)
        self._t_diag = 0.0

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
                      "error_class": self.error_class, "requested_server": self.requested_server, "diag": self.diag, **self._state}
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
            self.terminal.stop(wipe=self._wipe)
            with self._lock:
                self.status = "STOPPED"

    def _launch(self) -> bool:
        creds = self.get_credentials()
        if not creds:
            self._set("ERROR", "credentials unavailable")
            return False
        try:
            self.expected_login = str(creds["login"])
            self.requested_server = str(creds["server"])
            self.terminal.provision()           # copy the template first, THEN remember existing journal sizes
            self.journal.mark()
            log.info("launching terminal %s platform=%s requested_server=%s login=%s", self.terminal.terminal_id[:8],
                     self.terminal.platform, self.requested_server, "****" + self.expected_login[-4:])
            self.terminal.start(creds["login"], creds["password"], creds["server"])
            self.bridge = Bridge(self.terminal.files_dir)
            self._set("STARTING")
            return True
        except TerminalError as exc:
            self._set("ERROR", str(exc)[:200])
            return False
        finally:
            creds = None  # drop reference to the password

    def _refresh_diag(self) -> None:
        now = time.time()
        if now - self._t_diag < 5:
            return
        self._t_diag = now
        try:
            d = jr.classify(self.journal.read_new(), self.expected_login)
        except Exception:  # noqa: BLE001 - diagnostics must never break the worker
            return
        with self._lock:
            self.diag = {**d, "requested_server": self.requested_server}

    def _fail(self, cls: str, why: str) -> None:
        with self._lock:
            self.error_class = cls
        log.warning("terminal %s login failed class=%s requested_server=%s journal=%s", self.terminal.terminal_id[:8], cls,
                    self.requested_server, " | ".join(self.diag.get("lines", [])[-3:]))
        self._set("AUTH_FAILED", why)         # the report below still carries the journal lines; the wipe happens later
        self.terminal.stop()
        self.terminal.remove_startup_config()

    def _set(self, status: str, error: str = "") -> None:
        with self._lock:
            self.status, self.error = status, error

    # ------------------------------------------------------------- periodic work
    def _tick(self) -> None:
        if not self.terminal.is_running():
            if self.status in ("ERROR", "AUTH_FAILED"):
                return
            self._failures += 1
            if self._failures > self.max_start_failures:
                self._set("ERROR", "terminal keeps exiting")
                return
            self._set("STARTING", "terminal exited; restarting")
            time.sleep(min(2 ** self._failures, 30))
            self._launch()
            return
        if self.bridge is None or self.status == "AUTH_FAILED":
            return
        since = time.time() - self.terminal.launched_at
        try:
            ping = self.bridge.request("PING", timeout=3)
        except BridgeTimeout:
            if since > START_TIMEOUT_NO_EA and self.status != "ACTIVE":
                self._set("ERROR", "Expert Advisor not responding (is AutoTrading enabled and the EA compiled?)")
            return
        login = str(ping.get("login", "0"))
        connected = ping.get("connected") == "1"
        self.actual_server = ping.get("server", "")
        if login == "0":
            self._refresh_diag()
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
            # Report ACTIVE only together with real account data (balance/equity/demo flag), never before.
            self._t_state = 0.0
            self._collect()
            with self._lock:
                have_account = "account" in self._state
            if not have_account:
                return
            self._set("ACTIVE")
            self._had_active = True
            self._failures = 0
            self.terminal.remove_startup_config()
            return
        self._collect()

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
