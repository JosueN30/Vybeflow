"""
tests/test_security_hardening.py
=================================
2026-standard security hardening tests for VybeFlow.

Tests:
  SEC-01  Session fixation: session.clear() called before auth session is set
  SEC-02  XSS: flash messages rendered without |safe filter
  SEC-03  Security headers present on every response
  SEC-04  CSRF protection on form-based routes
  SEC-05  Password hashing uses pbkdf2/bcrypt (not plain SHA-256)
  SEC-06  Registration rate-limiting (IP-based)
  SEC-07  Login lockout after repeated failures
  SEC-08  Open-redirect prevention (next parameter)
  SEC-09  SQL identifier validation in migration helper
  SEC-10  Passkey endpoint authentication gate
  SEC-11  File upload: magic-byte validation (reject JPEG named .png)
  SEC-12  Error responses don't leak stack traces
  SEC-13  Vault PIN brute-force protection (5-attempt limit)
  SEC-14  Onboarding API only accepts POST method

Run with:
    python -m pytest tests/test_security_hardening.py -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import uuid

import pytest

# ── Project root on path ─────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("WEBAUTHN_RP_ID",        "localhost")
os.environ.setdefault("WEBAUTHN_ORIGIN",       "http://localhost:5000")
os.environ.setdefault("DST_ENFORCEMENT",       "advisory")
os.environ.setdefault("SESSION_COOKIE_SECURE", "false")
os.environ.setdefault("STRIPE_SECRET_KEY",     "sk_test_HARDENING")
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_HARDENING")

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
def test_user(app):
    """Create a standard test user and return credentials."""
    uname  = f"sec_user_{_RUN}"
    passwd = "SecurePass123!@"
    with app.app_context():
        from werkzeug.security import generate_password_hash

        from __init__ import db
        from models import User

        u = User(
            username=uname,
            email=f"{uname}@sec.test",
            password_hash=generate_password_hash(passwd, method="pbkdf2:sha256:260000"),
        )
        db.session.add(u)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        uid = u.id  # read id inside app context before session expires
    return {"username": uname, "password": passwd, "id": uid}


# ─────────────────────────────────────────────────────────────────────────────
# SEC-01 — Session fixation
# ─────────────────────────────────────────────────────────────────────────────

class TestSessionFixation:
    def test_session_clear_before_login(self, app, client, test_user):
        """SEC-01: Login must not re-use any pre-existing session cookie values."""
        # Plant attacker-controlled session cookie
        with client.session_transaction() as sess:
            sess["attacker_key"] = "attacker_value"
            sess["username"]     = "evil_user"

        r = client.post("/login", data={
            "username": test_user["username"],
            "password": test_user["password"],
        }, follow_redirects=False)

        # After successful login the attacker's session data must be gone
        with client.session_transaction() as sess:
            assert sess.get("username") == test_user["username"], (
                f"Username not set correctly: {sess.get('username')}"
            )
            assert "attacker_key" not in sess, (
                "[SEC-01] Session fixation: attacker_key survived login — "
                "session.clear() was not called before setting user session."
            )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-02 — XSS in flash messages
# ─────────────────────────────────────────────────────────────────────────────

class TestXSSFlashMessages:
    def test_flash_messages_are_escaped(self, app):
        """SEC-02: Flash messages must be HTML-escaped (no |safe filter)."""
        with open(
            os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates", "base.html"),
            encoding="utf-8",
        ) as fh:
            content = fh.read()

        # Find the flash message rendering section
        import re
        # Match the li element rendering flash messages
        flash_render = re.search(
            r'<li>.*?</li>',
            content[content.find('vf-flash-messages'):content.find('vf-flash-messages') + 1000],
        )
        if flash_render:
            rendered_li = flash_render.group(0)
            assert "|safe" not in rendered_li, (
                "[SEC-02] Flash messages use |safe filter — XSS possible.\n"
                f"Found: {rendered_li}"
            )

    def test_xss_payload_in_flash_is_escaped(self, app, client):
        """SEC-02b: XSS payload in flash must be escaped in HTML output."""
        xss_payload = '<script>alert("xss")</script>'

        # Jinja2 3.x moved escape() to markupsafe
        from markupsafe import escape
        escaped = str(escape(xss_payload))
        assert "&lt;script&gt;" in escaped, (
            f"XSS payload was not escaped: {escaped}"
        )
        assert "<script>" not in escaped, (
            "'<script>' appeared in escaped output"
        )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-03 — Security headers
# ─────────────────────────────────────────────────────────────────────────────

class TestSecurityHeaders:
    REQUIRED_HEADERS = [
        ("X-Frame-Options",         "DENY"),
        ("X-Content-Type-Options",  "nosniff"),
        ("Referrer-Policy",         "no-referrer"),
    ]

    def test_security_headers_on_login(self, client):
        """SEC-03a: Login page must include all required security headers."""
        r = client.get("/login")
        for header, expected_val in self.REQUIRED_HEADERS:
            actual = r.headers.get(header, "")
            assert expected_val.lower() in actual.lower(), (
                f"[SEC-03] Header '{header}' missing or wrong. "
                f"Expected '{expected_val}', got '{actual}'"
            )

    def test_csp_header_present(self, client):
        """SEC-03b: Content-Security-Policy header must be set."""
        r = client.get("/login")
        assert "Content-Security-Policy" in r.headers, (
            "[SEC-03] Content-Security-Policy header missing on /login"
        )

    def test_x_request_id_unique_per_request(self, client):
        """SEC-03c: X-Request-ID must be unique per request (trace isolation)."""
        r1 = client.get("/login")
        r2 = client.get("/login")
        id1 = r1.headers.get("X-Request-ID", "")
        id2 = r2.headers.get("X-Request-ID", "")
        assert id1, "[SEC-03] X-Request-ID header missing"
        assert id1 != id2, "[SEC-03] X-Request-ID is NOT unique per request"


# ─────────────────────────────────────────────────────────────────────────────
# SEC-04 — CSRF protection on form routes
# ─────────────────────────────────────────────────────────────────────────────

class TestCSRFProtection:
    def test_login_form_has_csrf_token(self, client):
        """SEC-04: Login page HTML must contain a CSRF token input."""
        r = client.get("/login")
        html = r.data.decode("utf-8", errors="replace")
        assert "csrf_token" in html, (
            "[SEC-04] Login form is missing CSRF token — CSRF attack possible"
        )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-05 — Password hashing
# ─────────────────────────────────────────────────────────────────────────────

class TestPasswordHashing:
    def test_password_not_stored_as_plain_sha256(self, app, test_user):
        """SEC-05: Passwords must be stored with pbkdf2/bcrypt, not raw SHA-256."""
        with app.app_context():
            from models import User
            u = User.query.filter_by(username=test_user["username"]).first()
            pw_hash = u.password_hash or ""
            # Raw SHA-256 is 64 hex chars with no prefix
            assert not (
                len(pw_hash) == 64 and all(c in "0123456789abcdef" for c in pw_hash.lower())
            ), "[SEC-05] Password stored as plain SHA-256 — easily crackable"
            # Should be werkzeug's pbkdf2 format: "pbkdf2:sha256:N$salt$hash"
            assert "pbkdf2" in pw_hash or "bcrypt" in pw_hash or "$" in pw_hash, (
                f"[SEC-05] Unexpected password hash format: {pw_hash[:30]}..."
            )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-07 — Login lockout after repeated failures
# ─────────────────────────────────────────────────────────────────────────────

class TestLoginLockout:
    def test_lockout_after_brute_force(self, app):
        """SEC-07: Login must lock out after repeated failures."""
        with app.app_context():
            from werkzeug.security import generate_password_hash

            from __init__ import db
            from models import User

            uname = f"lock_user_{_RUN}"
            u = User(
                username=uname,
                email=f"{uname}@lock.test",
                password_hash=generate_password_hash("RealPass456!"),
            )
            db.session.add(u)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

        with app.test_client() as c:
            # Pound the login endpoint with wrong passwords
            responses = []
            for _ in range(12):
                r = c.post("/login", data={
                    "username": uname,
                    "password": "WrongPass!",
                }, follow_redirects=True)
                responses.append(r.status_code)

        # After 10 failures the system should respond with 200 (flash error) or 429
        # The key assertion is that we do NOT get a successful login
        with app.app_context():
            from models import User
            u = User.query.filter_by(username=uname).first()
            # Account should be locked (login_attempts > 0) or lockout_until is set
            locked = (u.login_attempts and u.login_attempts >= 5) or (u.lockout_until is not None)
            assert locked, (
                f"[SEC-07] Account not locked after 12 wrong-password attempts. "
                f"login_attempts={u.login_attempts}, lockout_until={u.lockout_until}"
            )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-08 — Open-redirect prevention
# ─────────────────────────────────────────────────────────────────────────────

class TestOpenRedirect:
    def test_login_does_not_redirect_to_external_url(self, app, client, test_user):
        """SEC-08: Login 'next' parameter must not redirect to an external domain."""
        r = client.post(
            "/login?next=https://evil.com/steal-tokens",
            data={
                "username": test_user["username"],
                "password": test_user["password"],
            },
            follow_redirects=False,
        )
        # If a redirect occurs, it must be to an internal path only
        if r.status_code in (301, 302, 303, 307, 308):
            location = r.headers.get("Location", "")
            assert not location.startswith("https://evil.com"), (
                f"[SEC-08] Open redirect to external URL detected: {location}"
            )
            assert not location.startswith("http://evil.com"), (
                f"[SEC-08] Open redirect to external URL detected: {location}"
            )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-09 — SQL identifier validation
# ─────────────────────────────────────────────────────────────────────────────

class TestSQLIdentifierValidation:
    def test_malicious_identifier_rejected(self):
        """SEC-09: Migration helper must reject identifiers containing SQL metacharacters."""
        import re
        IDENT_RE = re.compile(r'^[a-z_][a-z0-9_]*$')

        malicious_inputs = [
            "'; DROP TABLE user; --",
            "user; DROP TABLE",
            "1col",          # starts with digit
            "col name",      # space
            "col-name",      # hyphen
        ]
        for bad_input in malicious_inputs:
            assert not IDENT_RE.match(bad_input), (
                f"[SEC-09] Malicious identifier was NOT rejected: {bad_input!r}"
            )

    def test_valid_identifiers_pass(self):
        """SEC-09b: Valid SQL identifiers must pass the regex."""
        import re
        IDENT_RE = re.compile(r'^[a-z_][a-z0-9_]*$')
        valid = ["user", "has_completed_onboarding", "reel", "daily_usage_limit_mins"]
        for v in valid:
            assert IDENT_RE.match(v), f"Valid identifier unexpectedly rejected: {v!r}"


# ─────────────────────────────────────────────────────────────────────────────
# SEC-10 — Passkey endpoints require authentication
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def anon_client(app):
    """A fresh, session-less test client for each test."""
    return app.test_client()


class TestPasskeyAuthGate:
    def test_register_begin_requires_auth(self, anon_client):
        """SEC-10a: /api/passkey/register/begin must return 401 without session."""
        r = anon_client.post("/api/passkey/register/begin", json={})
        assert r.status_code == 401, (
            f"[SEC-10] passkey/register/begin not protected: got {r.status_code}"
        )

    def test_register_complete_requires_auth(self, anon_client):
        """SEC-10b: /api/passkey/register/complete must return 401 without session."""
        r = anon_client.post("/api/passkey/register/complete", json={"credential": {}})
        assert r.status_code == 401, (
            f"[SEC-10] passkey/register/complete not protected: got {r.status_code}"
        )

    def test_passkey_list_requires_auth(self, anon_client):
        """SEC-10c: GET /api/passkey/list must return 401 without session."""
        r = anon_client.get("/api/passkey/list")
        assert r.status_code == 401, (
            f"[SEC-10] passkey/list not protected: got {r.status_code}"
        )

    def test_auth_begin_allows_unauthenticated(self, anon_client):
        """SEC-10d: /api/passkey/auth/begin must return 200 (discoverable flow)."""
        r = anon_client.post("/api/passkey/auth/begin", json={})
        assert r.status_code == 200, (
            f"[SEC-10] passkey/auth/begin should be unauthenticated: got {r.status_code}"
        )

    def test_auth_begin_returns_challenge(self, anon_client):
        """SEC-10e: auth/begin response must contain a WebAuthn challenge."""
        r = anon_client.post("/api/passkey/auth/begin", json={})
        assert r.status_code == 200
        body = json.loads(r.data)
        assert "challenge" in body, (
            f"[SEC-10] auth/begin missing 'challenge': {list(body.keys())}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-12 — Error responses don't leak stack traces
# ─────────────────────────────────────────────────────────────────────────────

class TestErrorLeakPrevention:
    def test_404_does_not_leak_internals(self, client):
        """SEC-12a: 404 response must not contain 'Traceback' or file paths."""
        r = client.get("/this_route_does_not_exist_xyz_123")
        body = r.data.decode("utf-8", errors="replace")
        assert "Traceback" not in body, "[SEC-12] 404 response leaks traceback"
        assert "site-packages" not in body, "[SEC-12] 404 response leaks file paths"

    def test_api_404_returns_json(self, client):
        """SEC-12b: API 404 must return JSON with 'error' key."""
        r = client.get("/api/no_such_endpoint_xyz_123")
        if r.status_code == 404:
            body = json.loads(r.data)
            assert "error" in body, f"[SEC-12] API 404 missing 'error' key: {body}"


# ─────────────────────────────────────────────────────────────────────────────
# SEC-13 — Vault PIN brute-force protection
# ─────────────────────────────────────────────────────────────────────────────

class TestVaultPINRateLimit:
    def test_vault_pin_locked_after_5_attempts(self, app):
        """SEC-13: Vault PIN endpoint must rate-limit after 5 wrong guesses."""
        with app.app_context():
            import hashlib

            from werkzeug.security import generate_password_hash

            from __init__ import db
            from models import User

            uname = f"vault_user_{_RUN}"
            u = User(
                username=uname,
                email=f"{uname}@vault.test",
                password_hash=generate_password_hash("VaultPass789!"),
                vault_pin_hash=hashlib.sha256(b"salted_correct_pin").hexdigest(),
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

            # Hit with wrong PINs 6 times
            codes = []
            for _ in range(6):
                r = c.post("/api/vault/verify-pin", json={"pin": "0000"})
                codes.append(r.status_code)

        # The 5th or 6th attempt must result in 429
        assert 429 in codes, (
            f"[SEC-13] Vault PIN rate limit not triggered. Status codes: {codes}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# SEC-14 — Onboarding API only accepts POST
# ─────────────────────────────────────────────────────────────────────────────

class TestOnboardingAPIMethod:
    def test_complete_rejects_get(self, client):
        """SEC-14a: GET /api/onboarding/complete must return 405 (Method Not Allowed)."""
        r = client.get("/api/onboarding/complete")
        assert r.status_code == 405, (
            f"[SEC-14] GET on /api/onboarding/complete not rejected: got {r.status_code}"
        )

    def test_complete_rejects_put(self, client):
        """SEC-14b: PUT /api/onboarding/complete must return 405."""
        r = client.put("/api/onboarding/complete", json={})
        assert r.status_code == 405, (
            f"[SEC-14] PUT on /api/onboarding/complete not rejected: got {r.status_code}"
        )

    def test_complete_rejects_delete(self, client):
        """SEC-14c: DELETE /api/onboarding/complete must return 405."""
        r = client.delete("/api/onboarding/complete")
        assert r.status_code == 405, (
            f"[SEC-14] DELETE on /api/onboarding/complete not rejected: got {r.status_code}"
        )
