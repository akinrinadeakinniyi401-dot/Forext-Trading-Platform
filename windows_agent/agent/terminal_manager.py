"""Creates, launches and wipes isolated MetaTrader terminal instances (one folder + one process each)."""
from __future__ import annotations

import os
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

    def write_startup_config(self, login: str, password: str, server: str, chart_symbol: str = "EURUSD") -> None:
        # Credentials exist on disk only between launch and the first successful EA handshake.
        for v in (login, password, server):
            if "\n" in v or "\r" in v:
                raise TerminalError("Invalid characters in credentials")
        ini = (f"[Common]\nLogin={login}\nPassword={password}\nServer={server}\nNewsEnable=0\nKeepPrivate=1\n"
               f"[Experts]\nAllowLiveTrading=1\nAllowDllImport=0\nEnabled=1\nAccount=0\nProfile=0\n"
               f"[StartUp]\nExpert={EA_NAME}\nSymbol={chart_symbol}\nPeriod=M1\n")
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

    def start(self, login: str, password: str, server: str) -> None:
        self.provision()
        self.stop(wipe=False)
        kill_processes_in_dir(self.dir)          # never run two sessions for the same account
        self.write_startup_config(login, password, server)
        exe = str(self.dir / EXE[self.platform])
        self._proc = self._launcher([exe, "/portable", f"/config:{self.config_path}"], str(self.dir))
        self.launched_at = time.time()

    def is_running(self) -> bool:
        if self._proc is None:
            return False
        poll = getattr(self._proc, "poll", None)
        return poll() is None if poll else True

    def stop(self, wipe: bool = False) -> None:
        if self._proc is not None:
            try:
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
