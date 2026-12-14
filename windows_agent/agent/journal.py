"""Read-only diagnostics from the MetaTrader journal (terminal log) so a failed login can be explained instead of guessed.

Only text appended AFTER the terminal was launched is considered (a baseline offset is recorded at launch), the account number
is masked, and no password can appear in a journal. The result is sent to the backend, which logs it (visible in Render logs).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

INVALID = "invalid_credentials"
UNREACHABLE = "server_unreachable"
BLOCKED = "account_blocked"
CONNECTED = "connected"
UNKNOWN = "no_result"

_PATTERNS = [
    (INVALID, re.compile(r"invalid account|wrong password|invalid password|incorrect (login|password)|authorization .*failed \(invalid", re.I)),
    (BLOCKED, re.compile(r"account (is )?(disabled|blocked|expired)|\((account )?(disabled|blocked|expired)\)", re.I)),
    (CONNECTED, re.compile(r"authori[sz]ed on", re.I)),                    # success must win over words like "Network"/"Access Point" in the same line
    (UNREACHABLE, re.compile(r"no connection|connection .*(failed|lost|refused)|timeout|timed out|cannot (resolve|connect)|server .*not found|"
                              r"unknown server|failed to connect|no access point available", re.I)),
]
_INTERESTING = re.compile(r"authoriz|login|connect|network|server|account|access point|invalid|timeout", re.I)


def _decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or raw.count(b"\x00") > len(raw) // 4:
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


class Journal:
    """kind="terminal": <dir>/Logs (Network/Terminal journal).  kind="mql": <dir>/MQL5/Logs (Experts tab: EA Print output)."""

    def __init__(self, terminal_dir: Path, platform: str, kind: str = "terminal"):
        base = Path(terminal_dir)
        if kind == "mql":
            m = "MQL5" if platform == "MT5" else "MQL4"
            self.dirs = [base / m / "Logs", base / m / "logs"]
        else:
            self.dirs = [base / "Logs", base / "logs"] if platform == "MT5" else [base / "logs", base / "Logs"]
        self._baseline: dict[str, int] = {}

    def _files(self) -> list[Path]:
        out: list[Path] = []
        for d in self.dirs:
            if d.is_dir():
                out += sorted(d.glob("*.log"))
        return out

    def mark(self) -> None:
        """Remember how much of each journal already exists so old lines are never mistaken for this attempt."""
        self._baseline = {str(f): f.stat().st_size for f in self._files()}

    def read_new(self, max_bytes: int = 200_000) -> str:
        chunks = []
        for f in self._files():
            try:
                size = f.stat().st_size
                start = self._baseline.get(str(f), 0)
                if size <= start:
                    continue
                with open(f, "rb") as fh:
                    fh.seek(start if (size - start) < max_bytes else size - max_bytes)
                    raw = fh.read()
                # UTF-16 files must be decoded from an even byte offset
                text = _decode((b"\xff\xfe" + raw) if (start and raw[:2] != b"\xff\xfe" and raw.count(b"\x00") > len(raw) // 4) else raw)
                chunks.append(text)
            except OSError:
                continue
        return "\n".join(chunks)


def mask(line: str, login: Optional[str]) -> str:
    if login and len(login) >= 4:
        line = line.replace(login, "****" + login[-4:])
    return re.sub(r"\s+", " ", line).strip()[:220]


def classify(text: str, login: Optional[str] = None, max_lines: int = 8) -> dict:
    """Return {"class": ..., "lines": [...]} using the most recent evidence in the journal."""
    lines = [ln for ln in text.splitlines() if ln.strip() and _INTERESTING.search(ln)]
    recent = lines[-40:]
    verdict = UNKNOWN
    for ln in reversed(recent):                       # newest evidence wins
        for cls, pat in _PATTERNS:
            if pat.search(ln):
                verdict = cls
                break
        if verdict != UNKNOWN:
            break
    return {"class": verdict, "lines": [mask(l, login) for l in recent[-max_lines:]]}


_EA_NAME = re.compile(r"ForexExecutionAgent|\bFEA\b", re.I)
_EA_OK = re.compile(r"loaded successfully|FEA init ok", re.I)
_EA_BAD = re.compile(r"initialization failed|initialisation failed|cannot load|failed to load|can't load|FEA init FAILED|expert .*(removed|stopped)", re.I)


def classify_ea(text: str, max_lines: int = 10) -> dict:
    """What the MQL (Experts) log says about our EA: did it load, did initialisation fail?"""
    lines = [ln for ln in text.splitlines() if ln.strip() and _EA_NAME.search(ln)]
    return {"loaded": any(_EA_OK.search(l) for l in lines), "failed": any(_EA_BAD.search(l) for l in lines),
            "lines": [re.sub(r"\s+", " ", l).strip()[:220] for l in lines[-max_lines:]]}
