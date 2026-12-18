"""Failure diagnostics that survive the wipe, without ever keeping credentials.

On any failed link the agent writes a *bundle* (a scrubbed copy of everything useful in the terminal folder) to the
diagnostics folder BEFORE the terminal directory is deleted:

  report.json            what the agent observed: attempts, symbols tried, EA handshake, process info, session, bridge paths
  startup.redacted.ini   the startup config with the password replaced
  terminal_journal/      MT5 Logs (Network/Terminal)         mql_logs/   MQL5 Logs (Experts tab: EA Print output)
  bridge/                status.txt, init files, pending in/out requests, done/ listing
  config/                *.ini only (never accounts.dat); servers.dat as a hash in report.json
  listing.txt            file tree with sizes + sha256 of the .ex5/.ex4

Never copied: accounts.dat, startup.ini, Bases/ (bulky market data), anything binary except hashed.
Every text file is scrubbed for the known secrets, and the finished bundle is re-scanned; offending files are removed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .journal import _decode

MAX_COPY = 400_000
NEVER_COPY = {"accounts.dat", "startup.ini"}
_SECRET_LINE = re.compile(r"(?im)^(\s*(?:password|passwd|pwd|certpassword|proxypassword)\s*=).*$")
_SECRET_INLINE = re.compile(r"(?i)(\b(?:cert|proxy)?(?:password|passwd|pwd)\b\s*[=:]\s*)[^\s,;|]+")


# ------------------------------------------------------------------------------------------ scrubbing
def scrub_text(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s and len(s) >= 3:
            text = text.replace(s, "***REDACTED***")
    return _SECRET_INLINE.sub(r"\1***REDACTED***", _SECRET_LINE.sub(r"\1***REDACTED***", text))


def _safe_tail(path: Path, limit: int = MAX_COPY) -> bytes:
    size = path.stat().st_size
    with open(path, "rb") as fh:
        if size > limit:
            fh.seek(size - limit - (size - limit) % 2)       # keep UTF-16 alignment
        return fh.read()


def _plain_read(src: Path) -> bytes:
    return _safe_tail(src)


def robust_read(src: Path) -> tuple[Optional[bytes], str]:
    """Read a log MetaTrader may still hold open. Tries a normal read, then a file copy, then (Windows) the backup-API copy via
    esentutl. Returns (bytes | None, error text). Never silent: the caller records the outcome in report.json."""
    errors = []
    try:
        return _plain_read(src), ""
    except OSError as exc:
        errors.append(f"read:{type(exc).__name__}")
    tmpdir = None
    try:
        import tempfile
        tmpdir = Path(tempfile.mkdtemp(prefix="diag_"))
        dst = tmpdir / "copy.log"
        try:
            shutil.copyfile(src, dst)
            return _safe_tail(dst), ""
        except OSError as exc:
            errors.append(f"copy:{type(exc).__name__}")
        if sys.platform == "win32":
            try:
                import subprocess
                subprocess.run(["esentutl.exe", "/y", str(src), "/d", str(dst), "/o"], capture_output=True, timeout=20)
                if dst.exists():
                    return _safe_tail(dst), ""
                errors.append("esentutl:no output")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"esentutl:{type(exc).__name__}")
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return None, ", ".join(errors)


def _copy_text(src: Path, dst: Path, secrets: list[str], capture: Optional[list] = None) -> None:
    raw, err = robust_read(src)
    entry = {"file": src.name, "source": str(src), "bytes": None if raw is None else len(raw), "error": err}
    if capture is not None:
        capture.append(entry)
    if raw is None:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(scrub_text(_decode(raw), secrets), encoding="utf-8")


def find_stray_data_folders(max_age_s: float = 3600) -> list[dict[str, str]]:
    """MetaTrader that ignored /portable keeps its data under %APPDATA%\\MetaQuotes\\Terminal\\<hash>. If our EA wrote a recent
    bridge/status.txt there, the agent is watching the wrong folder."""
    out = []
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return out
    root = Path(appdata) / "MetaQuotes" / "Terminal"
    try:
        for f in root.glob("*/MQL*/Files/bridge/status.txt"):
            age = datetime.now().timestamp() - f.stat().st_mtime
            if age < max_age_s:
                out.append({"status_file": str(f), "age_s": f"{age:.0f}"})
    except OSError:
        pass
    return out


def sha256(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


# ------------------------------------------------------------------------------------------ EA status file (bridge/status.txt)
def read_ea_status(files_dir: Path) -> Optional[dict[str, str]]:
    """Parse the status file the EA rewrites about once a second. None if the EA never wrote it."""
    p = Path(files_dir) / "bridge" / "status.txt"
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    out = {}
    for line in _decode(raw).splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    try:
        out["_age"] = f"{max(0.0, datetime.now().timestamp() - p.stat().st_mtime):.1f}"
    except OSError:
        pass
    return out or None


def norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(str(p).strip().replace("\\", "/"))).replace("\\", "/").rstrip("/").lower()


# ------------------------------------------------------------------------------------------ process / session facts
def session_id(pid: Optional[int]) -> Optional[int]:
    """Windows session of a process (0 = non-interactive services session: no desktop, MetaTrader charts/EAs may not start)."""
    if not pid or sys.platform != "win32":
        return None
    try:
        import ctypes
        sid = ctypes.c_ulong()
        if ctypes.windll.kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:  # noqa: BLE001
        pass
    return None


def process_facts(terminal) -> dict[str, Any]:
    pid = terminal.pid
    facts: dict[str, Any] = {"pid": pid, "running": terminal.is_running(), "exit_code": terminal.exit_code(),
                             "uptime_s": round(max(0.0, __import__("time").time() - terminal.launched_at), 1) if terminal.launched_at else None,
                             "terminal_session": session_id(pid), "agent_session": session_id(os.getpid()),
                             "command": [os.path.basename(terminal.command[0])] + terminal.command[1:] if getattr(terminal, "command", None) else None}
    try:
        import psutil
        facts["running_terminals_in_dir"] = [p.pid for p in psutil.process_iter(["exe"])
                                             if p.info.get("exe") and norm_path(p.info["exe"]).startswith(norm_path(str(terminal.dir)) + "/")]
    except Exception:  # noqa: BLE001
        pass
    return facts


# ------------------------------------------------------------------------------------------ the bundle
def _listing(root: Path, limit: int = 600) -> str:
    lines = []
    for i, p in enumerate(sorted(root.rglob("*"))):
        if i >= limit:
            lines.append("... truncated")
            break
        if "Bases" in p.relative_to(root).parts[:1]:
            continue
        try:
            rel = p.relative_to(root).as_posix()
            if p.is_dir():
                lines.append(f"[dir]  {rel}/")
            else:
                st = p.stat()
                extra = f"  sha256={sha256(p)}" if p.suffix.lower() in (".ex5", ".ex4", ".exe") or p.name == "servers.dat" else ""
                lines.append(f"{st.st_size:>10}  {datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M:%S}  {rel}{extra}")
        except OSError:
            continue
    return "\n".join(lines)


def archive_failure(terminal, report: dict[str, Any], secrets: list[str], out_root: Path, label: str = "failure",
                    max_keep: int = 8, max_age_days: int = 14) -> Path:
    """Write the scrubbed diagnostic bundle. Safe to call repeatedly (each call is a new bundle). Never raises."""
    root = Path(terminal.dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bundle = Path(out_root) / f"{stamp}_{terminal.terminal_id[:8]}_{re.sub(r'[^A-Za-z0-9_.-]', '', label)[:40]}"
    capture: list[dict] = []
    try:
        bundle.mkdir(parents=True, exist_ok=True)
        for sub_name, patterns in (("terminal_journal", ["Logs/*.log", "logs/*.log"]),
                                   ("mql_logs", ["MQL5/Logs/*.log", "MQL4/Logs/*.log", "MQL5/logs/*.log"]),
                                   ("config", ["Config/*.ini", "config/*.ini"]),
                                   ("bridge", ["MQL5/Files/bridge/*.txt", "MQL4/Files/bridge/*.txt", "MQL5/Files/bridge/in/*", "MQL5/Files/bridge/out/*",
                                               "MQL4/Files/bridge/in/*", "MQL4/Files/bridge/out/*"])):
            for pat in patterns:
                for f in sorted(root.glob(pat))[:60]:
                    if f.is_file() and f.name.lower() not in NEVER_COPY:
                        _copy_text(f, bundle / sub_name / f.relative_to(root).as_posix().replace("/", "__"), secrets, capture)
        for mdir in ("MQL5/Logs", "MQL4/Logs", "MQL5/logs"):
            d = root / mdir
            if d.is_dir():
                (bundle / "mql_logs").mkdir(exist_ok=True)
                (bundle / "mql_logs" / "directory_listing.txt").write_text(
                    "\n".join(f"{f.name}  {f.stat().st_size} bytes  {datetime.fromtimestamp(f.stat().st_mtime):%Y-%m-%d %H:%M:%S}" for f in sorted(d.glob("*"))) or "(empty)", encoding="utf-8")
        (bundle / "startup.redacted.ini").write_text(scrub_text(terminal.redacted_config(), secrets), encoding="utf-8")
        for d in ("MQL5/Files/bridge/done", "MQL4/Files/bridge/done"):
            dd = root / d
            if dd.is_dir():
                (bundle / "bridge").mkdir(exist_ok=True)
                (bundle / "bridge" / "done_listing.txt").write_text("\n".join(sorted(x.name for x in dd.iterdir())), encoding="utf-8")
        report = {**report, "terminal_dir": str(root), "bundle": str(bundle), "created_utc": stamp,
                  "servers_dat_sha256": next((sha256(p) for p in root.glob("[Cc]onfig/servers.dat")), None),
                  "ea_status_file": read_ea_status(root / ("MQL5" if terminal.platform == "MT5" else "MQL4") / "Files"),
                  "log_capture": capture, "stray_data_folders": find_stray_data_folders(),
                  "mql_experts_log_captured": any(c["file"].endswith(".log") and "Logs" in c["source"] and "MQL" in c["source"] and c["bytes"] for c in capture)}
        (bundle / "report.json").write_text(scrub_text(json.dumps(report, indent=2, default=str), secrets), encoding="utf-8")
        (bundle / "listing.txt").write_text(scrub_text(_listing(root), secrets), encoding="utf-8")
        leaks = verify_no_secrets(bundle, secrets)
        for f in leaks:                      # belt and braces: remove any file that still contains a secret
            try:
                f.unlink()
            except OSError:
                pass
        prune(Path(out_root), max_keep, max_age_days)
    except Exception as exc:  # noqa: BLE001 - diagnostics must never break the worker
        try:
            (bundle / "archive_error.txt").write_text(type(exc).__name__, encoding="utf-8")
        except OSError:
            pass
    return bundle


def verify_no_secrets(bundle: Path, secrets: Iterable[str]) -> list[Path]:
    needles = [s for s in secrets if s and len(s) >= 3]
    bad = []
    for f in bundle.rglob("*"):
        if not f.is_file():
            continue
        try:
            raw = f.read_bytes()
        except OSError:
            continue
        for s in needles:
            if s.encode("utf-8") in raw or s.encode("utf-16-le") in raw:
                bad.append(f)
                break
    return bad


def prune(out_root: Path, max_keep: int = 8, max_age_days: int = 14) -> None:
    try:
        bundles = sorted([p for p in Path(out_root).iterdir() if p.is_dir()], key=lambda p: p.name)
    except OSError:
        return
    cutoff = datetime.now().timestamp() - max_age_days * 86400
    for i, b in enumerate(bundles):
        if i < len(bundles) - max_keep or b.stat().st_mtime < cutoff:
            shutil.rmtree(b, ignore_errors=True)
