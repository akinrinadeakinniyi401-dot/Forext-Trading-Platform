import logging

import pytest

from app.core import security as sec
from app.core.logging import RedactingFilter, redact


def test_cipher_roundtrip_and_aad():
    c = sec.CredentialCipher(sec.generate_key())
    token = c.encrypt({"login": "123", "password": "s3cret!"}, aad="acct-1")
    assert "s3cret" not in token
    assert c.decrypt(token, aad="acct-1") == {"login": "123", "password": "s3cret!"}
    with pytest.raises(sec.CryptoError):
        c.decrypt(token, aad="acct-2")          # bound to the account id


def test_tamper_and_wrong_key_rejected():
    c = sec.CredentialCipher(sec.generate_key())
    t = c.encrypt("x", aad="a")
    with pytest.raises(sec.CryptoError):
        c.decrypt(t[:-4] + "AAAA", aad="a")
    with pytest.raises(sec.CryptoError):
        sec.CredentialCipher(sec.generate_key()).decrypt(t, aad="a")


def test_key_rotation_reads_previous_key():
    old, new = sec.generate_key(), sec.generate_key()
    token = sec.CredentialCipher(old).encrypt("hello", aad="a")
    c = sec.CredentialCipher(new, previous_key=old)
    assert c.decrypt(token, aad="a") == "hello"
    assert sec.CredentialCipher.key_id_of(token) != c.current_key_id


def test_bad_key_length():
    with pytest.raises(sec.CryptoError):
        sec.CredentialCipher("short")


def test_signature_verification_and_tamper():
    secret = sec.derive_agent_secret("srv1")
    assert secret != sec.derive_agent_secret("srv2")        # unique per server
    sig = sec.sign_request(secret, "POST", "/api/agent/sync", "1", "n" * 12, b"{}")
    assert sec.verify_signature(secret, "POST", "/api/agent/sync", "1", "n" * 12, b"{}", sig)
    assert not sec.verify_signature(secret, "POST", "/api/agent/sync", "1", "n" * 12, b'{"x":1}', sig)
    assert not sec.verify_signature(secret, "POST", "/api/agent/other", "1", "n" * 12, b"{}", sig)


def test_agent_signature_matches_backend_implementation():
    from agent.client import sign_request as agent_sign
    assert agent_sign("s", "POST", "/p", "1", "n", b"body") == sec.sign_request("s", "POST", "/p", "1", "n", b"body")


def test_nonce_cache_blocks_replay():
    n = sec.NonceCache()
    assert n.check_and_store("a") and not n.check_and_store("a")


def test_redaction_hides_secrets():
    assert "hunter2" not in redact("login ok password=hunter2 next")
    assert "hunter2" not in redact('{"password": "hunter2"}')
    assert "AAAA" not in redact("https://api.telegram.org/bot123456:" + "AAAA" * 10 + "/sendMessage")
    assert "ENR-abc" not in redact("token ENR-abcdefghijklmnopqrstuvwxyz")


def test_filter_redacts_exception_text(caplog):
    f = RedactingFilter()
    try:
        raise RuntimeError("failed password=topsecret")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("x", logging.ERROR, "f", 1, "boom", (), sys.exc_info())
    f.filter(rec)
    assert "topsecret" not in (rec.exc_text or "")


def test_mask_login():
    assert sec.mask_login("12345678").endswith("5678") and "1234" not in sec.mask_login("12345678")[:4]
