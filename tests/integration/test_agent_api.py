import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.security import derive_agent_secret, sign_request
from app.database.models import TerminalInstance, TradeCommand, VpsServer
from app.database.session import run_sync
from app.main import app
from app.vps_manager import service as vps
from tests.helpers import make_active_account, make_user


@pytest.fixture
def client():
    from app.database.models import Base
    from app.database.session import get_engine
    Base.metadata.drop_all(get_engine())          # let the app run its real Alembic migrations on an empty DB
    with TestClient(app) as c:
        yield c


def signed(client, server_id, path, payload, secret=None, ts=None, nonce="n0nce-abcdefgh-1"):
    body = json.dumps(payload).encode()
    ts = ts or str(time.time())
    secret = secret or derive_agent_secret(server_id)
    sig = sign_request(secret, "POST", path, ts, nonce, body)
    return client.post(path, content=body, headers={"X-Agent-Id": server_id, "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sig,
                                                    "Content-Type": "application/json"})


def enroll(client, name="V1"):
    token, _ = run_sync(lambda s: vps.create_enrollment_token(s, 111, name))
    r = client.post("/api/agent/enroll", json={"token": token, "info": {"cpu_cores": 4, "ram_mb": 8192, "storage_gb": 100, "hostname": "h", "os": "Win"}})
    return token, r


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_enrollment_single_use_and_secret_unique(client):
    token, r = enroll(client, "A")
    assert r.status_code == 200 and r.json()["server_id"]
    assert derive_agent_secret(r.json()["server_id"]) == r.json()["agent_secret"]
    assert client.post("/api/agent/enroll", json={"token": token, "info": {}}).status_code == 400   # reused
    assert client.post("/api/agent/enroll", json={"token": "ENR-nope", "info": {}}).status_code == 400
    _, r2 = enroll(client, "B")
    assert r2.json()["agent_secret"] != r.json()["agent_secret"]


def test_sync_requires_valid_signature_fresh_timestamp_and_unique_nonce(client):
    sid = enroll(client)[1].json()["server_id"]
    ok = signed(client, sid, "/api/agent/sync", {"terminals": []})
    assert ok.status_code == 200 and ok.json()["approved"] is False
    assert signed(client, sid, "/api/agent/sync", {}, secret="wrong-secret", nonce="n-aaaaaaaaaaaa-2").status_code == 401
    assert signed(client, sid, "/api/agent/sync", {}, ts=str(time.time() - 3600), nonce="n-aaaaaaaaaaaa-3").status_code == 401
    assert signed(client, sid, "/api/agent/sync", {}, nonce="n-aaaaaaaaaaaa-4").status_code == 200
    assert signed(client, sid, "/api/agent/sync", {}, nonce="n-aaaaaaaaaaaa-4").status_code == 401     # replay
    assert client.post("/api/agent/sync", json={}).status_code == 401                                    # unsigned
    other = enroll(client, "C")[1].json()
    assert signed(client, sid, "/api/agent/sync", {}, secret=other["agent_secret"], nonce="n-aaaaaaaaaaaa-5").status_code == 401   # another server's key


def test_body_tampering_detected(client):
    sid = enroll(client)[1].json()["server_id"]
    body = json.dumps({"terminals": []}).encode()
    ts, nonce = str(time.time()), "n-tamper-aaaaaaa"
    sig = sign_request(derive_agent_secret(sid), "POST", "/api/agent/sync", ts, nonce, body)
    r = client.post("/api/agent/sync", content=json.dumps({"terminals": [{"terminal_id": "x"}]}).encode(),
                    headers={"X-Agent-Id": sid, "X-Timestamp": ts, "X-Nonce": nonce, "X-Signature": sig})
    assert r.status_code == 401


def test_credentials_endpoint_only_serves_own_terminal(client):
    sid_a = enroll(client, "A")[1].json()["server_id"]
    sid_b = enroll(client, "B")[1].json()["server_id"]
    def setup(s):
        srv = s.get(VpsServer, sid_a)
        srv.approval_status, srv.max_terminals = "APPROVED", 2
        u = make_user(s, 77)
        acct, term = make_active_account(s, u, srv)
        from app.core.security import get_cipher
        from app.database.models import EncryptedCredential
        s.add(EncryptedCredential(account_id=acct.id, key_id="x", ciphertext=get_cipher().encrypt({"login": "1", "server": "S", "password": "pw!"}, aad=acct.id)))
        return term.id
    term_id = run_sync(setup)
    r = signed(client, sid_a, "/api/agent/credentials", {"terminal_id": term_id}, nonce="n-cred-aaaaaaaa1")
    assert r.status_code == 200 and r.json()["password"] == "pw!" and r.headers["cache-control"] == "no-store"
    assert signed(client, sid_b, "/api/agent/credentials", {"terminal_id": term_id}, nonce="n-cred-aaaaaaaa2").status_code == 404


def test_sync_ignores_reports_for_terminals_of_other_servers(client):
    sid_a = enroll(client, "A")[1].json()["server_id"]
    sid_b = enroll(client, "B")[1].json()["server_id"]
    def setup(s):
        srv = s.get(VpsServer, sid_a)
        u = make_user(s, 78)
        acct, term = make_active_account(s, u, srv)
        return term.id, acct.id
    term_id, acct_id = run_sync(setup)
    evil = {"terminals": [{"terminal_id": term_id, "status": "ACTIVE", "account": {"balance": 1e9, "equity": 1e9},
                           "positions": [{"ticket": "666", "symbol": "EURUSD", "direction": "BUY", "volume": 1, "open_price": 1}]}]}
    assert signed(client, sid_b, "/api/agent/sync", evil, nonce="n-evil-aaaaaaaaa").status_code == 200
    from app.database.models import OpenPosition, TradingAccount
    assert run_sync(lambda s: s.get(TradingAccount, acct_id).balance, write=False) != 1e9
    assert run_sync(lambda s: s.query(OpenPosition).count(), write=False) == 0


def test_webhook_secret_enforced(client, tg):
    from app.telegram.client import derive_webhook_secret
    upd = {"message": {"message_id": 1, "from": {"id": 5, "username": "x"}, "chat": {"id": 5, "type": "private"}, "text": "/start"}}
    assert client.post("/telegram/webhook", json=upd).status_code == 403
    assert client.post("/telegram/webhook", json=upd, headers={"X-Telegram-Bot-Api-Secret-Token": "bad"}).status_code == 403
    r = client.post("/telegram/webhook", json=upd, headers={"X-Telegram-Bot-Api-Secret-Token": derive_webhook_secret()})
    assert r.status_code == 200 and tg.sent


def test_installer_and_package_endpoints(client):
    assert "BackendUrl" in client.get("/agent/install.ps1").text
    assert client.get("/api/agent/package").status_code == 401
    token, _ = run_sync(lambda s: vps.create_enrollment_token(s, 111, "PK")), None
    r = client.get("/api/agent/package", headers={"X-Enrollment-Token": token[0]})
    assert r.status_code == 200 and r.content[:2] == b"PK"
    import io, zipfile
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert "windows_agent/agent/main.py" in names and "mt5/ForexExecutionAgent.mq5" in names and "mt4/ForexExecutionAgent.mq4" in names
