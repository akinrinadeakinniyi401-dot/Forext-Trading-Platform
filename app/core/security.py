"""Cryptographic helpers: credential encryption, enrollment tokens, agent request signing."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import get_settings


class CryptoError(Exception):
    """Raised for crypto failures. Never includes plaintext or key material."""


def _b64decode_key(value: str) -> bytes:
    raw = value.strip()
    pad = "=" * (-len(raw) % 4)
    for dec in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = dec(raw + pad)
            if len(key) == 32:
                return key
        except Exception:  # noqa: BLE001
            continue
    raise CryptoError("Encryption key must be base64 of exactly 32 bytes")


def generate_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def key_id(key: bytes) -> str:
    return hashlib.sha256(b"kid:" + key).hexdigest()[:8]


class CredentialCipher:
    """AES-256-GCM. Format ``v1.<key_id>.<b64(nonce||ciphertext||tag)>``; AAD binds the record id."""

    def __init__(self, current_key: str, previous_key: str = ""):
        if not current_key:
            raise CryptoError("MASTER_ENCRYPTION_KEY is not configured")
        self._keys: dict[str, bytes] = {}
        cur = _b64decode_key(current_key)
        self._current = key_id(cur)
        self._keys[self._current] = cur
        if previous_key:
            prev = _b64decode_key(previous_key)
            self._keys[key_id(prev)] = prev

    @property
    def current_key_id(self) -> str:
        return self._current

    def encrypt(self, plaintext: dict | str, aad: str) -> str:
        data = plaintext if isinstance(plaintext, str) else json.dumps(plaintext, separators=(",", ":"))
        nonce = os.urandom(12)
        ct = AESGCM(self._keys[self._current]).encrypt(nonce, data.encode(), aad.encode())
        return f"v1.{self._current}." + base64.urlsafe_b64encode(nonce + ct).decode()

    def decrypt(self, token: str, aad: str):
        try:
            ver, kid, body = token.split(".", 2)
            if ver != "v1" or kid not in self._keys:
                raise CryptoError("Unknown key or version")
            raw = base64.urlsafe_b64decode(body)
            out = AESGCM(self._keys[kid]).decrypt(raw[:12], raw[12:], aad.encode()).decode()
        except CryptoError:
            raise
        except Exception:  # noqa: BLE001 - never leak details
            raise CryptoError("Decryption failed") from None
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return out

    @staticmethod
    def key_id_of(token: str) -> str:
        return token.split(".", 2)[1]


def get_cipher() -> CredentialCipher:
    s = get_settings()
    return CredentialCipher(s.master_encryption_key, s.master_encryption_key_previous)


# ------------------------------------------------------------ enrollment tokens
def new_enrollment_token() -> str:
    return "ENR-" + secrets.token_urlsafe(24)


def hash_enrollment_token(token: str) -> str:
    secret = get_settings().enrollment_token_secret
    if not secret:
        raise CryptoError("ENROLLMENT_TOKEN_SECRET is not configured")
    return hmac.new(secret.encode(), token.strip().encode(), hashlib.sha256).hexdigest()


# ------------------------------------------------------------ agent request signing
def derive_agent_secret(server_id: str, version: int = 1) -> str:
    """Each VPS gets a unique secret derived from the master signing secret."""
    master = get_settings().vps_agent_signing_secret
    if not master:
        raise CryptoError("VPS_AGENT_SIGNING_SECRET is not configured")
    mac = hmac.new(master.encode(), f"agent:{server_id}:{version}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def body_hash(body: bytes) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def sign_request(secret: str, method: str, path: str, ts: str, nonce: str, body: bytes) -> str:
    msg = "\n".join([method.upper(), path, ts, nonce, body_hash(body)])
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def verify_signature(secret: str, method: str, path: str, ts: str, nonce: str, body: bytes, signature: str) -> bool:
    expected = sign_request(secret, method, path, ts, nonce, body)
    return hmac.compare_digest(expected, signature or "")


class NonceCache:
    """In-memory replay protection (valid because exactly one web instance runs)."""

    def __init__(self, ttl: int = 180):
        self.ttl = ttl
        self._seen: dict[str, float] = {}

    def check_and_store(self, key: str) -> bool:
        now = time.time()
        if len(self._seen) > 5000:
            self._seen = {k: v for k, v in self._seen.items() if now - v < self.ttl}
        if key in self._seen and now - self._seen[key] < self.ttl:
            return False
        self._seen[key] = now
        return True


def constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def mask_login(login: str) -> str:
    login = str(login)
    return "*" * max(len(login) - 4, 4) + login[-4:]


def login_hash(platform: str, broker: str, server: str, login: str) -> str:
    """Stable keyed fingerprint to prevent the same broker account being linked twice."""
    key = get_settings().master_encryption_key or "unset"
    msg = f"{platform}|{broker}|{server.strip().lower()}|{login.strip()}"
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()
