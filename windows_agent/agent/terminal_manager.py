"""Creates, launches and wipes isolated MetaTrader terminal instances (one folder + one process each)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

EXE = {"MT5": "terminal64.exe", "MT4": "terminal.exe"}
MQL = {"MT5": "MQL5", "MT4": "MQL4"}
EA_NAME = "ForexExecutionAgent"


class TerminalError(Exception):
    pass


def kill_processes_in_dir(directory: Path) -> int:
    """Kill every process whose executable lives inside ``directory``.

    Prevents duplicate terminal sessions for one account: terminals may survive an agent restart, and a second
    terminal logging into the same account would fight the first one."""
    try:
        import psutil
    except ImportError:  # pragma: no cover
        return 0
    root = os.path.normcase(os.path.abspath(str(directory)))
    killed = 0
    for proc in psutil.process_iter(["exe"]):
        try:
            exe = proc.info.get("exe")
            if exe and os.path.normcase(os.path.abspath(exe)).startswith(root + os.sep):
                proc.kill()
                proc.wait(timeout=10)
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
            continue
    return killed


def _default_launcher(cmd: list[str], cwd: str) -> subprocess.Popen:
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return subprocess.Popen(cmd, cwd=cwd, creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class TerminalInstance:
    def __init__(self, terminals_root: str, templates_root: str, terminal_id: str, platform: str, broker: str,
                 launcher: Callable[[list[str], str], Any] = _default_launcher):
        self.terminal_id, self.platform, self.broker = terminal_id, platform, broker
        self.templates_root = Path(templates_root)
        self.dir = Path(terminals_root) / terminal_id
        self.files_dir = self.dir / MQL[platform] / "Files"
        self._launcher = launcher
        self._proc: Optional[Any] = None
        self.launched_at: float = 0.0

    # ------------------------------------------------------------------ provisioning
    def template_dir(self) -> Path:
        for name in (f"{self.platform}_{self.broker}", self.platform):
            p = self.templates_root / name
            if (p / EXE[self.platform]).exists():
                return p
        raise TerminalError(f"No terminal template for {self.platform}/{self.broker}. See docs/VPS_SETUP.md (prepare terminal template).")

    def provision(self) -> None:
        if not (self.dir / EXE[self.platform]).exists():
            shutil.copytree(self.template_dir(), self.dir, dirs_exist_ok=True)
        (self.files_dir / "bridge" / "in").mkdir(parents=True, exist_ok=True)
        (self.files_dir / "bridge" / "out").mkdir(parents=True, exist_ok=True)
        (self.files_dir / "bridge" / "done").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ run
    @property
    def config_path(self) -> Path:
        return self.dir / "startup.ini"

    def write_startup_config(self, login: str, password: str, server: str, chart_symbol: Optional[str] = "EURUSD") -> None:
        # Credentials exist on disk only between launch and the first successful EA handshake.
        for v in (login, password, server):
            if "\n" in v or "\r" in v:
                raise TerminalError("Invalid characters in credentials")
        for v in (chart_symbol or "",):
            if "\n" in v or "\r" in v:
                raise TerminalError("Invalid chart symbol")
        # The EA is attached by [StartUp]; that only works if the chart symbol EXISTS on this broker (Exness e.g. EURUSDm, not EURUSD).
        start = f"[StartUp]\nExpert={EA_NAME}\n" + (f"Symbol={chart_symbol}\nPeriod=M1\n" if chart_symbol else "")
        ini = (f"[Common]\nLogin={login}\nPassword={password}\nServer={server}\nNewsEnable=0\nKeepPrivate=1\n"
               f"[Experts]\nAllowLiveTrading=1\nAllowDllImport=0\nEnabled=1\nAccount=0\nProfile=0\n" + start)
        self.config_path.write_text(ini, encoding="utf-8")
        try:
            os.chmod(self.config_path, 0o600)
        except OSError:
            pass

    def remove_startup_config(self) -> None:
        try:
            if self.config_path.exists():
                # best-effort overwrite before delete
                self.config_path.write_text("x" * 64)
                self.config_path.unlink()
        except OSError:
            pass

    def start(self, login: str, password: str, server: str, chart_symbol: Optional[str] = "EURUSD") -> None:
        self.provision()
        self.stop(wipe=False)
        kill_processes_in_dir(self.dir)          # never run two sessions for the same account
        self.write_startup_config(login, password, server, chart_symbol)
        exe = str(self.dir / EXE[self.platform])
        self.chart_symbol = chart_symbol
        self.command = [exe, "/portable", f"/config:{self.config_path}"]
        self._proc = self._launcher(self.command, str(self.dir))
        self.launched_at = time.time()
        self.exit_code_value: Optional[int] = None

    @property
    def pid(self) -> Optional[int]:
        return getattr(self._proc, "pid", None)

    def exit_code(self) -> Optional[int]:
        """Exit code if the terminal process has ended (None while running / unknown)."""
        poll = getattr(self._proc, "poll", None)
        code = poll() if poll else None
        if code is not None:
            self.exit_code_value = code
        return getattr(self, "exit_code_value", None)

    def redacted_config(self) -> str:
        """The startup config with the password removed - the only form that may be written to diagnostics."""
        try:
            text = self.config_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return re.sub(r"(?im)^(password\s*=).*$", r"\1***REDACTED***", text)

    def is_running(self) -> bool:
        if self._proc is None:
            return False
        poll = getattr(self._proc, "poll", None)
        return poll() is None if poll else True

    def stop(self, wipe: bool = False, graceful: bool = False) -> None:
        """Stop the terminal. graceful=True first asks MetaTrader to close (WM_CLOSE) so it flushes its journal and Experts logs,
        and only force-kills if it has not exited after a few seconds."""
        if self._proc is not None:
            self.exit_code()
            try:
                if graceful and sys.platform == "win32" and self.pid:
                    try:
                        subprocess.run(["taskkill", "/PID", str(self.pid)], capture_output=True, timeout=5)   # no /F: sends WM_CLOSE
                        self._proc.wait(timeout=10)
                    except Exception:  # noqa: BLE001
                        pass
                if getattr(self._proc, "poll", lambda: None)() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=10)
                    except Exception:  # noqa: BLE001
                        self._proc.kill()
            except Exception:  # noqa: BLE001
                pass
            self._proc = None
        if wipe:
            kill_processes_in_dir(self.dir)
            self.remove_startup_config()
            shutil.rmtree(self.dir, ignore_errors=True)


# ------------------------------------------------------------------------------------------ chart symbol selection
MAJORS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "AUDUSD", "BTCUSD")
BROKER_SYMBOL_CANDIDATES = {
    "exness": ["EURUSDm", "EURUSD", "EURUSDz", "EURUSDc", "EURUSD.", "XAUUSDm", "BTCUSDm"],
    "deriv": ["EURUSD", "Volatility 75 Index", "Step Index", "Boom 1000 Index"],
}
GENERIC_CANDIDATES = ["EURUSD", "GBPUSD", "XAUUSD", "US30", "BTCUSD"]


def discover_symbols(terminal_dir: Path, server: str) -> list[str]:
    """Symbols the terminal already holds history for on this server (Bases/<server>/history/<SYMBOL>)."""
    out: list[str] = []
    bases = Path(terminal_dir) / "Bases"
    try:
        for d in bases.iterdir():
            if d.is_dir() and d.name.lower() == server.strip().lower():
                hist = d / "history"
                if hist.is_dir():
                    out = sorted(x.name for x in hist.iterdir() if x.is_dir())
    except OSError:
        return []
    preferred = [s for s in out if s.upper().startswith(MAJORS)]
    return preferred + [s for s in out if s not in preferred][:3]


class SymbolCache:
    """Remembers which chart symbol worked for a broker/server so later links attach the EA on the first try."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _key(broker: str, server: str) -> str:
        return f"{broker.lower()}|{server.strip().lower()}"

    def get(self, broker: str, server: str) -> Optional[str]:
        return self._load().get(self._key(broker, server))

    def put(self, broker: str, server: str, symbol: str) -> None:
        data = self._load()
        data[self._key(broker, server)] = symbol
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, indent=1), encoding="utf-8")
        except OSError:
            pass


def chart_candidates(terminal_dir: Path, broker: str, server: str, cached: Optional[str], limit: int = 5) -> list[Optional[str]]:
    """Ordered symbols to try as the startup chart. A trailing None means 'no Symbol/Period at all' (last resort)."""
    seq: list[Optional[str]] = []
    for s in ([cached] if cached else []) + discover_symbols(terminal_dir, server) + BROKER_SYMBOL_CANDIDATES.get(broker.lower(), GENERIC_CANDIDATES):
        if s and s not in seq:
            seq.append(s)
    return seq[: limit - 1] + [None]
