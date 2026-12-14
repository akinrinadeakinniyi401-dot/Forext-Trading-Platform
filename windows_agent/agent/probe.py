"""`python -m agent probe`: test ONE account end-to-end on this VPS using the exact production code path, but
  * without Telegram or Render,
  * read-only (the worker refuses every trading command; only PING/ACCOUNT/POSITIONS/SYMBOLS/RATES are used),
  * aborting if the account turns out not to be a demo account (unless --allow-real is given),
  * leaving a scrubbed diagnostics bundle and wiping the terminal folder afterwards.
The password is read with getpass, kept in memory only, and scrubbed from every file."""
from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Callable

from .config import AgentConfig, agent_home
from .terminal_manager import SymbolCache, TerminalInstance
from .worker import TerminalWorker


def run_probe(cfg: AgentConfig, platform: str, broker: str, login: str, server: str, password: str, timeout: int = 600,
              allow_real: bool = False, out: Callable[[str], None] = print, poll: float = 3.0,
              launcher=None, symbol_cache_path: Path | None = None) -> int:
    tid = "probe-" + uuid.uuid4().hex[:8]
    kwargs = {"launcher": launcher} if launcher else {}
    inst = TerminalInstance(cfg.terminals_root, cfg.templates_root, tid, platform, broker, **kwargs)
    creds = {"login": login, "server": server, "password": password, "platform": platform}
    w = TerminalWorker(inst, "probe", lambda: dict(creds), diag_root=Path(cfg.diagnostics_root),
                       symbol_cache=SymbolCache(symbol_cache_path or agent_home() / "symbol_cache.json"), read_only=True)
    out(f"PROBE {platform} {broker} server={server} login=****{login[-4:]}  (read-only: no orders will be sent)")
    w.start()
    code, last = 1, None
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            time.sleep(poll)
            snap = (w.status, w.attempt, w.error_class)
            if snap != last:
                last = snap
                sym = w.candidates[w.attempt] if w.attempt < len(w.candidates) else None
                out(f"  status={w.status} attempt={w.attempt + 1}/{max(len(w.candidates), 1)} chart_symbol={sym} class={w.error_class or '-'} {w.error}")
                for line in (w.diag.get("lines") or [])[-3:]:
                    out(f"    evidence: {line}")
            if w.status == "ACTIVE":
                acct = w.bridge.request("ACCOUNT", timeout=10)
                is_demo = acct.get("is_demo") == "1"
                out(f"  EA handshake OK: version={w.ea_info.get('version')} data_path={w.ea_info.get('data_path')} chart={w.ea_info.get('chart_symbol')} "
                    f"answered_after={w.ea_info.get('answered_after_s')}s trade_allowed={w.ea_info.get('trade_allowed')}")
                out(f"  Logged in: account=****{str(acct.get('login'))[-4:]} server={acct.get('server')} demo={is_demo} balance={acct.get('balance')} "
                    f"{acct.get('currency')} margin_mode={acct.get('margin_mode')}")
                if not is_demo and not allow_real:
                    out("  ABORT: this is NOT a demo account. Nothing was traded; wiping the terminal.")
                    code = 3
                    break
                pos = w.bridge.request("POSITIONS", timeout=10)
                syms = w.bridge.request("SYMBOLS", timeout=30)
                rates = w.bridge.request("RATES", {"symbol": w.ea_info.get("chart_symbol") or "EURUSD", "tf": "M5", "count": 50}, timeout=15)
                out(f"  read-only checks: positions={len(pos.get('rows', []))} symbols={len(syms.get('rows', []))} bars({w.ea_info.get('chart_symbol')})={len(rates.get('rows', []))}")
                out("  RESULT: OK - the full account-linking path works on this VPS.")
                code = 0
                break
            if w.status in ("AUTH_FAILED", "ERROR") and w.error_class:
                out(f"  RESULT: FAILED class={w.error_class}: {w.error}")
                code = 2
                break
        else:
            out("  RESULT: TIMEOUT - no verdict within the time limit.")
            code = 4
    finally:
        path = w.diag_path or w.archive_now("probe_" + ("ok" if code == 0 else "failed"), [password])
        w.request_stop(wipe=True)
        w.join(timeout=60)
        out(f"Diagnostics bundle (scrubbed, no credentials): {path}")
        out("Terminal folder wiped. Nothing was traded.")
    return code
