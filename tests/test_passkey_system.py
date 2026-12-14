"""
tests/test_passkey_system.py
============================
FIDO2 / WebAuthn Passkey system tests.

Covers:
  PK-01  auth/begin returns valid WebAuthn PublicKeyCredentialRequestOptions
  PK-02  auth/complete rejects malformed / missing credentials
  PK-03  register/begin requires authentication
  PK-04  register/complete requires authentication
  PK-05  register/begin returns valid PublicKeyCredentialCreationOptions
  PK-06  Recovery flow is enumeration-safe (always returns 200)
  PK-07  Recovery/complete rejects invalid tokens
  PK-08  Recovery/begin rate-limits at 3/15min
  PK-09  PasskeyCredential model has required columns
  PK-10  TrustedDevice model has required columns
  PK-11  passkey.js serves required symbols
  PK-12  Login page shows passkey button

Run with:
    python -m pytest tests/test_passkey_system.py -v
"""

from __future__ import annotations

import json
import os
import sys
import uuid

import pytest
import requests

# ── Project root on path ─────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("WEBAUTHN_RP_ID",        "localhost")
os.environ.setdefault("WEBAUTHN_ORIGIN",       "http://localhost:5000")
os.environ.setdefault("DST_ENFORCEMENT",       "advisory")
os.environ.setdefault("SESSION_COOKIE_SECURE", "false")

_RUN = uuid.uuid4().hex[:8]


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def app():
    from app import create_app
    a, _ = create_app(test_config={
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
    })
    return a


@pytest.fixture(scope="module")
def client(app):
    return app.test_client()


@pytest.fixture(scope="module")
def authed_client(app):
    """Return a client authenticated as a test user."""
    with app.app_context():
        from werkzeug.security import generate_password_hash

        from __init__ import db
        from models import User

        uname = f"pk_user_{_RUN}"
        u = User(
            username=uname,
            email=f"{uname}@pk.test",
            password_hash=generate_password_hash("PasskeyTest123!"),
        )
        db.session.add(u)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        uid = u.id

    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["username"]  = uname
            sess["user_id"]   = uid
            sess["logged_in"] = True
        yield c


# ─────────────────────────────────────────────────────────────────────────────
# PK-01 — auth/begin (discoverable, no auth required)
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyAuthBegin:
    def test_auth_begin_returns_200(self, client):
        """PK-01a: auth/begin must return 200."""
        r = client.post("/api/passkey/auth/begin", json={})
        assert r.status_code == 200, f"Got {r.status_code}: {r.data[:300]}"

    def test_auth_begin_has_challenge(self, client):
        """PK-01b: auth/begin response must include 'challenge'."""
        r = client.post("/api/passkey/auth/begin", json={})
        body = json.loads(r.data)
        assert "challenge" in body, f"'challenge' missing: {list(body.keys())}"

    def test_auth_begin_has_rpId(self, client):
        """PK-01c: auth/begin must include 'rpId'."""
        r = client.post("/api/passkey/auth/begin", json={})
        body = json.loads(r.data)
        assert "rpId" in body, f"'rpId' missing: {list(body.keys())}"

    def test_auth_begin_has_timeout(self, client):
        """PK-01d: auth/begin must include 'timeout' > 0."""
        r = client.post("/api/passkey/auth/begin", json={})
        body = json.loads(r.data)
        assert body.get("timeout", 0) > 0, f"Bad timeout: {body.get('timeout')}"

    def test_auth_begin_allowCredentials_is_list(self, client):
        """PK-01e: auth/begin allowCredentials must be a list."""
        r = client.post("/api/passkey/auth/begin", json={})
        body = json.loads(r.data)
        assert isinstance(body.get("allowCredentials"), list), (
            f"allowCredentials not a list: {type(body.get('allowCredentials'))}"
        )

    def test_auth_begin_userVerification_set(self, client):
        """PK-01f: auth/begin must set userVerification."""
        r = client.post("/api/passkey/auth/begin", json={})
        body = json.loads(r.data)
        assert "userVerification" in body, "'userVerification' field missing"


# ─────────────────────────────────────────────────────────────────────────────
# PK-02 — auth/complete (bad credential)
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyAuthComplete:
    def test_bad_credential_rejected(self, client):
        """PK-02a: auth/complete with malformed credential must return 400/401."""
        r = client.post("/api/passkey/auth/complete", json={
            "credential": {"id": "bad", "rawId": "bad", "type": "public-key",
                           "response": {}}
        })
        assert r.status_code in (400, 401), (
            f"[PK-02] Bad credential not rejected; got {r.status_code}"
        )

    def test_empty_credential_rejected(self, client):
        """PK-02b: Empty credential body must return 400."""
        r = client.post("/api/passkey/auth/complete", json={})
        assert r.status_code in (400, 401, 422), (
            f"[PK-02] Empty body not rejected; got {r.status_code}"
        )

    def test_complete_has_error_on_failure(self, client):
        """PK-02c: Failed auth/complete response must include 'error' key."""
        r = client.post("/api/passkey/auth/complete", json={
            "credential": {"id": "bad", "rawId": "bad", "type": "public-key",
                           "response": {}}
        })
        body = json.loads(r.data or r.get_data())
        assert "error" in body, (
            f"[PK-02] Error response missing 'error' key: {body}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# PK-03 / PK-04 — register/begin and register/complete require auth
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyRegisterAuth:
    def test_register_begin_requires_auth(self, client):
        """PK-03: register/begin must return 401 without session."""
        r = client.post("/api/passkey/register/begin", json={})
        assert r.status_code == 401, (
            f"[PK-03] register/begin not gated: got {r.status_code}"
        )

    def test_register_complete_requires_auth(self, client):
        """PK-04: register/complete must return 401 without session."""
        r = client.post("/api/passkey/register/complete", json={"credential": {}})
        assert r.status_code == 401, (
            f"[PK-04] register/complete not gated: got {r.status_code}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# PK-05 — register/begin (authenticated)
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyRegisterBegin:
    def test_register_begin_returns_200(self, authed_client):
        """PK-05a: Authenticated register/begin returns 200."""
        r = authed_client.post("/api/passkey/register/begin", json={})
        assert r.status_code == 200, (
            f"[PK-05] register/begin with auth returned {r.status_code}: {r.data[:300]}"
        )

    def test_register_begin_has_challenge(self, authed_client):
        """PK-05b: register/begin response must include 'challenge'."""
        r = authed_client.post("/api/passkey/register/begin", json={})
        if r.status_code == 200:
            body = json.loads(r.data)
            assert "challenge" in body or "publicKey" in body, (
                f"[PK-05] challenge missing from register/begin: {list(body.keys())}"
            )

    def test_register_begin_has_rp_info(self, authed_client):
        """PK-05c: register/begin must include relying-party info."""
        r = authed_client.post("/api/passkey/register/begin", json={})
        if r.status_code == 200:
            body = json.loads(r.data)
            # Check either top-level or nested under publicKey
            rp = body.get("rp") or body.get("publicKey", {}).get("rp", {})
            assert rp or "rp" in str(body), (
                f"[PK-05] RP info missing from register/begin: {body}"
            )


# ─────────────────────────────────────────────────────────────────────────────
# PK-06 — Recovery: enumeration-safe
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyRecoveryEnumeration:
    def test_recovery_begin_always_200(self, client):
        """PK-06a: recovery/begin must always return 200 (enumeration-safe)."""
        r = client.post("/api/passkey/recovery/begin",
                        json={"email": "nobody@does.not.exist.vibe"})
        assert r.status_code == 200, (
            f"[PK-06] recovery/begin returned {r.status_code} — enumeration possible"
        )

    def test_recovery_begin_ok_true(self, client):
        """PK-06b: recovery/begin response must have ok=True to prevent enumeration."""
        r = client.post("/api/passkey/recovery/begin",
                        json={"email": "nobody@does.not.exist.vibe"})
        body = json.loads(r.data)
        assert body.get("ok") is True, (
            f"[PK-06] recovery/begin ok!=True: {body}"
        )

    def test_recovery_message_not_revealing(self, client):
        """PK-06c: recovery/begin message must not indicate if email exists."""
        r = client.post("/api/passkey/recovery/begin",
                        json={"email": "nobody@does.not.exist.vibe"})
        msg = json.loads(r.data).get("message", "").lower()
        # The message should NOT confirm the email is not registered
        assert "not registered" not in msg, "[PK-06] Response leaks email existence"
        assert "not found" not in msg, "[PK-06] Response leaks email existence"


# ─────────────────────────────────────────────────────────────────────────────
# PK-07 — Recovery/complete rejects invalid tokens
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyRecoveryComplete:
    def test_bad_token_rejected(self, client):
        """PK-07: recovery/complete with bad token returns 400."""
        r = client.post("/api/passkey/recovery/complete", json={
            "token": "0" * 64
        })
        assert r.status_code == 400, (
            f"[PK-07] Bad recovery token not rejected: got {r.status_code}"
        )

    def test_bad_token_has_error(self, client):
        """PK-07b: recovery/complete error response must have 'error' key."""
        r = client.post("/api/passkey/recovery/complete", json={"token": "bad"})
        body = json.loads(r.data)
        assert "error" in body, f"[PK-07] 'error' key missing: {body}"


# ─────────────────────────────────────────────────────────────────────────────
# PK-08 — Recovery/begin rate-limiting
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyRecoveryRateLimit:
    def test_rate_limited_at_3_per_15min(self, app):
        """PK-08: recovery/begin must rate-limit (429) at 3 requests per 15 min."""
        with app.test_client() as c:
            codes = []
            for _ in range(5):
                r = c.post("/api/passkey/recovery/begin",
                           json={"email": "ratelimit@test.vibe"})
                codes.append(r.status_code)

        assert 429 in codes, (
            f"[PK-08] Rate limiting not triggered after 5 attempts. Codes: {codes}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# PK-09 — PasskeyCredential model columns
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyCredentialModel:
    REQUIRED_COLUMNS = [
        "credential_id", "user_id", "public_key", "sign_count",
        "device_name", "last_used_at",
    ]

    def test_required_columns_exist(self, app):
        """PK-09: PasskeyCredential must have all required FIDO2 columns."""
        with app.app_context():
            from models_security import PasskeyCredential
            for col in self.REQUIRED_COLUMNS:
                assert hasattr(PasskeyCredential, col), (
                    f"[PK-09] PasskeyCredential missing column: '{col}'"
                )


# ─────────────────────────────────────────────────────────────────────────────
# PK-10 — TrustedDevice model columns
# ─────────────────────────────────────────────────────────────────────────────

class TestTrustedDeviceModel:
    REQUIRED_COLUMNS = [
        "user_id", "trust_token", "fp_hash", "expires_at",
    ]

    def test_required_columns_exist(self, app):
        """PK-10: TrustedDevice must have all required columns."""
        with app.app_context():
            from models_security import TrustedDevice
            for col in self.REQUIRED_COLUMNS:
                assert hasattr(TrustedDevice, col), (
                    f"[PK-10] TrustedDevice missing column: '{col}'"
                )


# ─────────────────────────────────────────────────────────────────────────────
# PK-11 — passkey.js must export required symbols
# ─────────────────────────────────────────────────────────────────────────────

class TestPasskeyJS:
    REQUIRED_SYMBOLS = [
        "VybeZero", "registerPasskey", "authenticateWithPasskey",
        "encryptDM", "X-VF-DST", "initE2EKeys", "triggerStepUp",
    ]

    def test_required_symbols_present(self, client):
        """PK-11: passkey.js must export all VybeZero security symbols."""
        r = client.get("/static/js/passkey.js")
        assert r.status_code == 200, f"passkey.js not served: {r.status_code}"
        body = r.data.decode("utf-8", errors="replace")
        for sym in self.REQUIRED_SYMBOLS:
            assert sym in body, f"[PK-11] passkey.js missing symbol: '{sym}'"


# ─────────────────────────────────────────────────────────────────────────────
# PK-12 — Login page passkey UI
# ─────────────────────────────────────────────────────────────────────────────

class TestLoginPagePasskey:
    def test_passkey_button_present(self, client):
        """PK-12a: Login page must contain the passkey sign-in button."""
        r = client.get("/login")
        html = r.data.decode("utf-8", errors="replace")
        assert "vf-passkey-login-btn" in html, (
            "[PK-12] Passkey login button not found in login page HTML"
        )

    def test_passkey_js_included(self, client):
        """PK-12b: Login page must include passkey.js script tag."""
        r = client.get("/login")
        html = r.data.decode("utf-8", errors="replace")
        assert "passkey.js" in html, (
            "[PK-12] passkey.js script tag not found in login page HTML"
        )


# ─────────────────────────────────────────────────────────────────────────────
# PK-13 — Database tables exist
# ─────────────────────────────────────────────────────────────────────────────

class TestSecurityDatabaseTables:
    REQUIRED_TABLES = [
        "passkey_credential", "trusted_device",
        "risk_event", "behavioral_baseline", "recovery_token",
    ]

    def test_security_tables_created(self, app):
        """PK-13: All security tables must exist in the database."""
        with app.app_context():
            from sqlalchemy import inspect

            from __init__ import db
            insp = inspect(db.engine)
            tables = set(insp.get_table_names())
            for tbl in self.REQUIRED_TABLES:
                assert tbl in tables, (
                    f"[PK-13] Security table '{tbl}' does not exist. "
                    f"Found: {sorted(tables)}"
                )
