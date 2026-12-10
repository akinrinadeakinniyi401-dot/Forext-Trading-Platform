"""Authentication of VPS agent requests: per-server derived secret + HMAC signature + timestamp + nonce."""
from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from app.core.config import get_settings
from app.core.security import NonceCache, derive_agent_secret, verify_signature
from app.database.models import VpsServer
from app.database.session import run_db

_nonces = NonceCache()
_ip_hits: dict[str, deque] = defaultdict(lambda: deque(maxlen=60))


def rate_limit(request: Request, limit: int = 10, window: float = 60.0) -> None:
    ip = request.client.host if request.client else "?"
    q = _ip_hits[ip]
    now = time.monotonic()
    q.append(now)
    if len([t for t in q if now - t < window]) > limit:
        raise HTTPException(429, "Too many requests")


async def authenticate_agent(request: Request) -> tuple[str, bytes]:
    """Returns (server_id, raw_body). Raises 401 on any failure (no detail leaked)."""
    body = await request.body()
    h = request.headers
    sid, ts, nonce, sig = h.get("x-agent-id", ""), h.get("x-timestamp", ""), h.get("x-nonce", ""), h.get("x-signature", "")
    window = get_settings().agent_signature_window_seconds
    try:
        if not (sid and ts and nonce and sig) or abs(time.time() - float(ts)) > window or len(nonce) < 12:
            raise ValueError
    except ValueError:
        raise HTTPException(401, "Unauthorized") from None

    def lookup(s):
        v = s.get(VpsServer, sid)
        return None if v is None or v.approval_status == "REJECTED" else v.secret_version

    version = await run_db(lookup, write=False)
    if version is None:
        raise HTTPException(401, "Unauthorized")
    secret = derive_agent_secret(sid, version)
    if not verify_signature(secret, request.method, request.url.path, ts, nonce, body, sig):
        raise HTTPException(401, "Unauthorized")
    if not _nonces.check_and_store(f"{sid}:{nonce}"):
        raise HTTPException(401, "Unauthorized")      # replayed request
    return sid, body
