"""File bridge between the agent and the MetaTrader Expert Advisor (EA 1.2.0 protocol).

Request  : <MQLx>/Files/bridge/in/<id>.cmd     UTF-8 ``key=value`` lines, written EXACTLY (bytes) to <id>.tmp then renamed
Response : <MQLx>/Files/bridge/out/<id>.res    ``status=OK|ERR`` / ``error=..`` / ``key=value`` / ``R|f1|f2|..`` rows, ``req_id=<id>``, ``#END``
           (the EA writes <id>.res.tmp and renames it, so a visible .res is always complete)
The response name is derived from the REQUEST FILE NAME, and every response echoes ``req_id`` so a stale response can never be mistaken
for the answer to a newer request.

Two independent diagnostics paths, neither of which needs directory enumeration or request parsing inside the EA:
  * probe mailbox  bridge/probe_in.txt -> bridge/probe_out.txt  (fixed names; the EA also reports what it sees: find errors, open errors, listing)
  * slot transport: requests written as bridge/in/slot_0.cmd (the EA checks that exact name with FileIsExist), used automatically if the
    EA is alive and answers the probe but cannot enumerate the request folder.
Nothing secret ever travels through the bridge (credentials are only in the one-time startup config).
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SLOT_STEM = "slot_0"


class BridgeError(Exception):
    pass


class BridgeTimeout(BridgeError):
    pass


def _clean(v: Any) -> str:
    return str(v).replace("\r", " ").replace("\n", " ")


def _decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


class Bridge:
    def __init__(self, files_dir: Path, transport: str = "enum"):
        self.files_dir = Path(files_dir)
        self.base = self.files_dir / "bridge"
        self.inbox = self.base / "in"
        self.outbox = self.base / "out"
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        self.transport = transport                # "enum" (<id>.cmd) | "slots" (slot_0.cmd)
        self._lock = threading.Lock()             # one request in flight (required for the slot transport, harmless otherwise)

    # ------------------------------------------------------------------ requests
    def request(self, op: str, params: dict[str, Any] | None = None, timeout: float = 10.0, req_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            return self._request(op, params, timeout, req_id)

    def _request(self, op: str, params: dict[str, Any] | None, timeout: float, req_id: str | None) -> dict[str, Any]:
        rid = req_id or uuid.uuid4().hex[:16]
        stem = SLOT_STEM if self.transport == "slots" else rid
        lines = [f"op={op}", f"id={rid}"] + [f"{k}={_clean(v)}" for k, v in (params or {}).items() if v is not None]
        tmp, final = self.inbox / f"{stem}.tmp", self.inbox / f"{stem}.cmd"
        res_path = self.outbox / f"{stem}.res"
        if self.transport == "slots":
            self._unlink(res_path)                # a leftover answer to an earlier slot request must not be consumed
        with open(tmp, "wb") as fh:               # exact bytes: no newline translation, no BOM
            fh.write(("\n".join(lines) + "\n").encode("utf-8"))
        os.replace(tmp, final)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if res_path.exists():
                try:
                    text = _decode(res_path.read_bytes())
                except OSError:
                    time.sleep(0.05)
                    continue
                if "#END" not in text:
                    time.sleep(0.05)
                    continue
                parsed = self.parse(text)
                self._unlink(res_path)
                if parsed.get("req_id") not in (None, rid):
                    continue                      # stale answer to an older request: discard and keep waiting
                return parsed
            time.sleep(0.05)
        self._unlink(final)                       # never leave a stale request that could execute later
        self._unlink(tmp)
        raise BridgeTimeout(f"no response for {op} (transport={self.transport}, waited {timeout:.1f}s)")

    def ping(self, timeout: float = 3.0) -> dict[str, Any]:
        """PING with a nonce the EA must echo, proving this exact request was answered by a live EA."""
        nonce = uuid.uuid4().hex[:12]
        r = self.request("PING", {"nonce": nonce}, timeout=timeout)
        r["nonce_ok"] = r.get("nonce") == nonce
        return r

    @staticmethod
    def _unlink(p: Path) -> None:
        try:
            p.unlink()
        except OSError:
            pass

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

    # ------------------------------------------------------------------ probe mailbox + self-test
    def probe(self, timeout: float = 4.0) -> dict[str, Any]:
        """Fixed-name round trip (no enumeration, no request parsing in the EA). Returns what the EA reports about its own view."""
        nonce = uuid.uuid4().hex[:12]
        pin, pout = self.base / "probe_in.txt", self.base / "probe_out.txt"
        tmp = self.base / "probe_in.tmp"
        self._unlink(pout)
        with open(tmp, "wb") as fh:
            fh.write(f"nonce={nonce}\n".encode("utf-8"))
        os.replace(tmp, pin)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pout.exists():
                try:
                    text = _decode(pout.read_bytes())
                except OSError:
                    time.sleep(0.05)
                    continue
                if "#END" in text:
                    parsed = self.parse(text)
                    self._unlink(pout)
                    if parsed.get("nonce") == nonce:
                        return parsed
                    continue
            time.sleep(0.05)
        self._unlink(pin)
        raise BridgeTimeout(f"no probe answer within {timeout:.1f}s")

    def ea_log_tail(self, n: int = 14) -> list[str]:
        try:
            text = _decode((self.base / "ea_log.txt").read_bytes()[-60_000:])
        except OSError:
            return []
        return [ln.strip()[:240] for ln in text.splitlines() if ln.strip()][-n:]

    def selftest(self, probe_timeout: float = 4.0, ping_timeout: float = 3.0) -> dict[str, Any]:
        """End-to-end diagnosis of the bridge. Verdicts:
        ok                      PING answered with the right nonce (current transport)
        slots_ok                enumeration is broken but the fixed-name slot works; transport switched to "slots"
        request_path_failed     EA answers the probe but cannot discover/open/answer requests (see probe fields)
        ea_not_servicing_bridge EA is alive (status file) but does not answer even the fixed-name probe"""
        out: dict[str, Any] = {"transport_before": self.transport, "probe": None, "ping": None, "slots_ping": None}
        try:                                                  # PING first: the EA has then really tried to discover/open a request
            ping = self.ping(ping_timeout)                    # and its probe answer reports what happened
            if ping.get("nonce_ok") or "nonce" not in ping:
                out["ping"] = ping
        except BridgeTimeout:
            pass
        lingering = self.inbox / "selftest_probe.cmd"          # keep a request in the folder while probing, so the EA's own
        try:                                                   # listing/open counters describe exactly this situation
            with open(lingering, "wb") as fh:
                fh.write(b"op=PING\nid=selftest_probe\nnonce=selftest\n")
            out["probe"] = self.probe(probe_timeout)
        except BridgeTimeout:
            pass
        finally:
            self._unlink(lingering)
            self._unlink(self.outbox / "selftest_probe.res")
        if out["ping"]:
            out["verdict"] = "ok"
        elif out["probe"]:
            previous = self.transport
            self.transport = "slots"
            try:
                out["slots_ping"] = self.ping(ping_timeout + 1)
                out["verdict"] = "slots_ok"
            except BridgeTimeout:
                self.transport = previous
                out["verdict"] = "request_path_failed"
        else:
            out["verdict"] = "ea_not_servicing_bridge"
        out["transport_after"] = self.transport
        out["ea_log"] = self.ea_log_tail()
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
