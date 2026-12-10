"""Endpoints used by the Windows VPS agents (outbound HTTPS from the VPS)."""
from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app.accounts import service as accounts
from app.api.security.agent_auth import authenticate_agent, rate_limit
from app.core.logging import get_logger
from app.database.models import VpsServer
from app.database.session import run_db
from app.monitoring.agent_sync import process_sync
from app.vps_manager import service as vps

log = get_logger("agent_api")
router = APIRouter()
ROOT = Path(__file__).resolve().parents[3]


@router.post("/api/agent/enroll")
async def enroll(request: Request):
    rate_limit(request, limit=10)
    data = await request.json()
    token = str(data.get("token", ""))
    info = data.get("info") or {}
    info["host"] = info.get("host") or (request.client.host if request.client else "")

    def do(s):
        server, secret = vps.enroll_server(s, token, info)
        return {"server_id": server.id, "agent_secret": secret, "name": server.name}
    try:
        return await run_db(do)
    except vps.EnrollmentError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/api/agent/sync")
async def sync(request: Request):
    sid, body = await authenticate_agent(request)
    payload = json.loads(body or b"{}")

    def do(s):
        server = s.get(VpsServer, sid)
        return process_sync(s, server, payload)
    return await run_db(do)


@router.post("/api/agent/credentials")
async def credentials(request: Request):
    """Release decrypted credentials for ONE terminal that belongs to the calling VPS, over TLS."""
    sid, body = await authenticate_agent(request)
    terminal_id = str(json.loads(body or b"{}").get("terminal_id", ""))
    creds = await run_db(accounts.get_credentials_for_terminal, sid, terminal_id)
    if creds is None:
        raise HTTPException(404, "No credentials available for this terminal")
    return Response(content=json.dumps(creds), media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/api/agent/package")
async def package(request: Request, x_enrollment_token: str = Header(default="")):
    """Agent source zip. Requires a valid, unused enrollment token (does not consume it)."""
    rate_limit(request, limit=10)
    ok = await run_db(lambda s: vps.validate_token(s, x_enrollment_token) is not None, write=False)
    if not ok:
        raise HTTPException(401, "Unauthorized")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for folder in ("windows_agent", "mt4", "mt5"):
            for p in (ROOT / folder).rglob("*"):
                if p.is_file() and "__pycache__" not in p.parts:
                    z.write(p, p.relative_to(ROOT).as_posix())
    return Response(content=buf.getvalue(), media_type="application/zip")


@router.get("/agent/install.ps1")
async def installer():
    """The installer script is public and contains no secrets."""
    path = ROOT / "scripts" / "install_vps.ps1"
    if not path.exists():
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="text/plain")
