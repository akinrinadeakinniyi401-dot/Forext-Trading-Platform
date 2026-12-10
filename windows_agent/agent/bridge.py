"""File bridge between the agent and the MetaTrader Expert Advisor.

Request  : <MQLx>/Files/bridge/in/<id>.cmd   lines of ``key=value`` (written to .tmp then renamed)
Response : <MQLx>/Files/bridge/out/<id>.res  ``status=OK|ERR`` / ``error=..`` / ``key=value`` / ``R|f1|f2|..`` rows
The EA deletes the request after answering; the agent deletes the response after reading.
Nothing secret ever travels through the bridge (credentials are only in the one-time startup config).
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any


class BridgeError(Exception):
    pass


class BridgeTimeout(BridgeError):
    pass


def _clean(v: Any) -> str:
    return str(v).replace("\r", " ").replace("\n", " ")


class Bridge:
    def __init__(self, files_dir: Path):
        self.inbox = Path(files_dir) / "bridge" / "in"
        self.outbox = Path(files_dir) / "bridge" / "out"
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)

    def request(self, op: str, params: dict[str, Any] | None = None, timeout: float = 10.0, req_id: str | None = None) -> dict[str, Any]:
        rid = req_id or uuid.uuid4().hex[:16]
        lines = [f"op={op}", f"id={rid}"] + [f"{k}={_clean(v)}" for k, v in (params or {}).items() if v is not None]
        tmp, final = self.inbox / f"{rid}.tmp", self.inbox / f"{rid}.cmd"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, final)
        res_path = self.outbox / f"{rid}.res"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if res_path.exists():
                try:
                    text = res_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    time.sleep(0.05)
                    continue
                if not text.endswith("\n#END\n") and "#END" not in text:
                    time.sleep(0.05)       # EA still writing
                    continue
                try:
                    res_path.unlink()
                except OSError:
                    pass
                return self.parse(text)
            time.sleep(0.05)
        try:
            final.unlink()                 # never leave a stale request that could execute later
        except OSError:
            pass
        raise BridgeTimeout(f"no response for {op}")

    @staticmethod
    def parse(text: str) -> dict[str, Any]:
        out: dict[str, Any] = {"rows": []}
        for line in text.splitlines():
            if not line or line == "#END":
                continue
            if line.startswith("R|"):
                out["rows"].append(line[2:].split("|"))
            elif "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v
        out["ok"] = out.get("status") == "OK"
        return out

    def cleanup_stale(self, max_age: float = 120.0) -> None:
        now = time.time()
        for d in (self.inbox, self.outbox):
            for f in d.glob("*"):
                try:
                    if now - f.stat().st_mtime > max_age:
                        f.unlink()
                except OSError:
                    pass
