"""Signed HTTPS client for the backend (outbound only)."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any
from urllib.parse import urlparse

import httpx


def sign_request(secret: str, method: str, path: str, ts: str, nonce: str, body: bytes) -> str:
    """Must match app.core.security.sign_request on the backend."""
    msg = "\n".join([method.upper(), path, ts, nonce, hashlib.sha256(body or b"").hexdigest()])
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


class BackendClient:
    def __init__(self, base_url: str, server_id: str, secret: str, timeout: float = 25.0, transport: Any = None):
        if not base_url.startswith("https://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
            raise ValueError("Backend URL must use https://")
        self.base = base_url.rstrip("/")
        self.server_id, self.secret = server_id, secret
        self._http = httpx.Client(timeout=timeout, transport=transport)

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":")).encode()
        ts, nonce = str(time.time()), secrets.token_hex(12)
        headers = {"Content-Type": "application/json", "X-Agent-Id": self.server_id, "X-Timestamp": ts, "X-Nonce": nonce,
                   "X-Signature": sign_request(self.secret, "POST", urlparse(self.base + path).path, ts, nonce, body)}
        resp = self._http.post(self.base + path, content=body, headers=headers)
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        self._http.close()


def enroll(base_url: str, token: str, info: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
    r = httpx.post(base_url.rstrip("/") + "/api/agent/enroll", json={"token": token, "info": info}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"Enrollment failed ({r.status_code}): {r.text[:200]}")
    return r.json()
