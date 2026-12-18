"""VPS agent main loop: signed sync with the backend + terminal workers."""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import platform
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from . import AGENT_VERSION
from .client import BackendClient, enroll
from .config import AgentConfig, agent_home
from . import diagnostics as dg
from .terminal_manager import SymbolCache, TerminalInstance
from .worker import TerminalWorker

log = logging.getLogger("agent")


def setup_logging() -> None:
    d = agent_home() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(d / "agent.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(h)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def system_info(cfg: AgentConfig) -> dict[str, Any]:
    info: dict[str, Any] = {"hostname": socket.gethostname(), "os": f"{platform.system()} {platform.release()} {platform.version()}",
                            "agent_version": AGENT_VERSION}
    try:
        import psutil
        info.update(cpu_cores=psutil.cpu_count(logical=True), ram_mb=int(psutil.virtual_memory().total / 1048576),
                    storage_gb=int(psutil.disk_usage(str(Path(cfg.terminals_root).anchor or "/")).total / 1e9))
    except Exception:  # noqa: BLE001
        pass
    tp = Path(cfg.templates_root)
    info["templates"] = sorted(p.name.replace("_", ":", 1) if "_" in p.name else p.name for p in tp.iterdir() if p.is_dir()) if tp.exists() else []
    return info


def resources() -> dict[str, Any]:
    try:
        import psutil
        return {"cpu_pct": psutil.cpu_percent(interval=None), "ram_pct": psutil.virtual_memory().percent,
                "disk_pct": psutil.disk_usage(Path.home().anchor or "/").percent}
    except Exception:  # noqa: BLE001
        return {}


class Agent:
    def __init__(self, cfg: AgentConfig, client: Any, launcher: Optional[Callable] = None):
        self.cfg, self.client, self.launcher = cfg, client, launcher
        self.workers: dict[str, TerminalWorker] = {}
        self._missing: dict[str, int] = {}
        self._stopped_reports: set[str] = set()
        self._stop = threading.Event()

    # ------------------------------------------------------------ worker management
    def _creds_fetcher(self, terminal_id: str) -> Callable[[], Optional[dict]]:
        def fetch() -> Optional[dict]:
            try:
                return self.client.post("/api/agent/credentials", {"terminal_id": terminal_id})
            except httpx.HTTPError as exc:
                log.warning("credential fetch failed: %s", type(exc).__name__)
                return None
        return fetch

    def _ensure_worker(self, t: dict) -> None:
        tid = t["terminal_id"]
        w = self.workers.get(tid)
        if w is not None and w.is_alive():
            return
        kwargs = {"launcher": self.launcher} if self.launcher else {}
        inst = TerminalInstance(self.cfg.terminals_root, self.cfg.templates_root, tid, t["platform"], t.get("broker", ""), **kwargs)
        w = TerminalWorker(inst, t["account_id"], self._creds_fetcher(tid), self.cfg.max_start_failures,
                           diag_root=Path(self.cfg.diagnostics_root), symbol_cache=SymbolCache(agent_home() / "symbol_cache.json"))
        self.workers[tid] = w
        w.start()
        log.info("started worker for terminal %s", tid[:8])

    def _wipe_without_worker(self, tid: str, platform: str) -> None:
        """Wipe a terminal no worker owns (e.g. after an agent restart). If it never worked, keep a scrubbed bundle first."""
        inst = TerminalInstance(self.cfg.terminals_root, self.cfg.templates_root, tid, platform, "")
        if inst.dir.exists():
            never_worked = inst.config_path.exists() or not (inst.files_dir / "bridge" / "status.txt").exists()
            if never_worked:
                inst.stop()
                dg.archive_failure(inst, {"error_class": "wiped_without_worker", "platform": platform}, [], Path(self.cfg.diagnostics_root), "wiped_without_worker")
        inst.stop(wipe=True)

    def apply(self, resp: dict[str, Any]) -> None:
        listed = set()
        for t in resp.get("terminals", []):
            tid = t["terminal_id"]
            listed.add(tid)
            if t["action"] == "run":
                self._ensure_worker(t)
            elif t["action"] == "stop_wipe":
                w = self.workers.get(tid)
                if w is not None and w.is_alive():
                    w.request_stop(wipe=True)
                elif tid not in self._stopped_reports:
                    self._wipe_without_worker(tid, t["platform"])
                    self._stopped_reports.add(tid)
        for tid, subs in (resp.get("subscriptions") or {}).items():
            if tid in self.workers:
                self.workers[tid].set_subscriptions(subs)
        for cmd in resp.get("commands", []):
            w = self.workers.get(cmd["terminal_id"])
            if w is not None:
                w.submit(cmd)
        # terminals the backend no longer lists are stopped after two consecutive absences
        for tid in list(self.workers):
            if tid in listed:
                self._missing.pop(tid, None)
                continue
            self._missing[tid] = self._missing.get(tid, 0) + 1
            if self._missing[tid] >= 2:
                self.workers[tid].request_stop(wipe=True)
                self.workers.pop(tid)
                self._missing.pop(tid, None)

    def build_payload(self) -> dict[str, Any]:
        terminals, results = [], []
        for tid, w in list(self.workers.items()):
            rep, res = w.drain()
            terminals.append(rep)
            results += res
            if not w.is_alive() and w.status == "STOPPED":
                self.workers.pop(tid, None)
        for tid in list(self._stopped_reports):
            terminals.append({"terminal_id": tid, "status": "STOPPED"})
        info = system_info(self.cfg)
        return {"agent_version": AGENT_VERSION, "resources": {**resources(), **{k: info.get(k) for k in ("cpu_cores", "ram_mb", "storage_gb", "templates") if info.get(k) is not None}},
                "terminals": terminals, "results": results}

    def cycle(self) -> dict[str, Any]:
        payload = self.build_payload()
        resp = self.client.post("/api/agent/sync", payload)
        self._stopped_reports.clear()
        self.apply(resp)
        return resp

    def run_forever(self) -> None:
        log.info("agent %s started", AGENT_VERSION)
        backoff = 1.0
        while not self._stop.is_set():
            try:
                resp = self.cycle()
                backoff = 1.0
                delay = float(resp.get("poll_seconds", self.cfg.poll_seconds))
            except Exception as exc:  # noqa: BLE001  - Render restarts / network blips: keep running, terminals keep their broker-side SL/TP
                log.warning("sync failed: %s", type(exc).__name__)
                delay = min(backoff, 30.0)
                backoff *= 2
            self._stop.wait(delay)
        for w in self.workers.values():
            w.request_stop(wipe=False)

    def stop(self) -> None:
        self._stop.set()


def cmd_enroll(args: argparse.Namespace) -> None:
    home = agent_home()
    home.mkdir(parents=True, exist_ok=True)
    cfg = AgentConfig(backend_url=args.backend, server_id="", agent_secret="", terminals_root=args.terminals_root, templates_root=args.templates_root)
    info = system_info(cfg)
    res = enroll(args.backend, args.token, info)
    cfg.server_id, cfg.agent_secret = res["server_id"], res["agent_secret"]
    cfg.save()
    print(f"Registered as '{res['name']}'. Waiting for administrator approval in Telegram (/servers).")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--backend", required=True)
    e.add_argument("--token", required=True)
    e.add_argument("--terminals-root", default=r"C:\TradingAgent\terminals")
    e.add_argument("--templates-root", default=r"C:\TradingAgent\templates")
    sub.add_parser("run")
    sub.add_parser("check")
    bt = sub.add_parser("bridgetest", help="PING a RUNNING terminal's EA through the file bridge and print where it stops (read-only)")
    bt.add_argument("--files-dir", required=True, help=r"the terminal's MQL5\Files folder, e.g. C:\TradingAgent\terminals\<id>\MQL5\Files")
    pr = sub.add_parser("probe", help="safely test ONE demo account on this VPS without Telegram/Render (read-only, never trades)")
    pr.add_argument("--platform", choices=["MT4", "MT5"], default="MT5")
    pr.add_argument("--broker", default="exness")
    pr.add_argument("--login", required=True)
    pr.add_argument("--server", required=True)
    pr.add_argument("--timeout", type=int, default=600)
    pr.add_argument("--allow-real", action="store_true", help="NOT recommended: by default a non-demo account aborts the probe")
    args = ap.parse_args(argv)
    setup_logging()
    if args.cmd == "bridgetest":
        from .bridge import Bridge
        from .diagnostics import read_ea_status
        files = Path(args.files_dir)
        print(f"files dir : {files}  (exists={files.is_dir()})")
        print(f"EA status : {read_ea_status(files)}")
        res = Bridge(files).selftest()
        print(f"verdict   : {res['verdict']}   transport: {res['transport_before']} -> {res['transport_after']}")
        print(f"probe     : {res['probe']}")
        print(f"PING      : {res['ping'] or res['slots_ping']}")
        print("EA bridge log (last lines):")
        for line in res["ea_log"]:
            print("   ", line)
        return 0 if res["verdict"] in ("ok", "slots_ok") else 2
    if args.cmd == "enroll":
        cmd_enroll(args)
        return 0
    cfg = AgentConfig.load()
    if args.cmd == "probe":
        import getpass
        from .probe import run_probe
        return run_probe(cfg, args.platform, args.broker, args.login, args.server, getpass.getpass("Demo account TRADING password (not shown, never saved): "),
                         args.timeout, allow_real=args.allow_real)
    client = BackendClient(cfg.backend_url, cfg.server_id, cfg.agent_secret, cfg.request_timeout)
    if args.cmd == "check":
        Agent(cfg, client).cycle()
        print("Backend reachable and authenticated.")
        return 0
    Agent(cfg, client).run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
