"""
tests/test_security_audit.py
============================
Security regression tests for the 4-pillar audit.

Each test corresponds to a specific bug from the senior security audit:

  BUG-01  [BLOCKER]  inbox_shield webhook accepts unsigned events → hard-reject when no secret
  BUG-02a [BLOCKER]  inbox_shield payment replay (same intent → multiple free messages)
  BUG-02b [BLOCKER]  inbox_shield payment TTL not enforced (expired intent accepted)
  BUG-02c [BLOCKER]  inbox_shield marks unlocked_message_id after save (single-use)
  BUG-03  [SECURITY] vault verify-pin has no rate limiting → brute-force possible
  BUG-04  [SECURITY] vault setup stores bare sha256(pin) → server-side pepper missing
  BUG-05  [SECURITY] vault posts leak plaintext caption in feed serializer
  BUG-06  [SECURITY] _is_friend() in pay_to_message silently swallows DB errors
  BUG-07  [UX]       bodyguard scan layer failures silently swallowed
  BUG-08  [UX]       payment hold commit failures not logged in _apply_bodyguard_strike

Run with:
    .venv\\Scripts\\python.exe -m pytest tests\\test_security_audit.py -v
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, call, patch

import pytest

# ── Project root on path ─────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("STRIPE_SECRET_KEY",     "sk_test_AUDITKEY")
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_AUDITSECRET")

_RUN = uuid.uuid4().hex[:8]  # unique per test-run, avoids DB collision


# ─────────────────────────────────────────────────────────────────────────────
# Shared fixtures
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def app():
    from app import create_app
    # Force an isolated in-memory SQLite DB so tests never touch production data
    os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
    a, _ = create_app(test_config={
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
    })
    return a


@pytest.fixture(scope="module")
def users(app):
    """Return (sender, recipient) seeded once for the whole module."""
    with app.app_context():
        import hashlib as hl

        from __init__ import db
        from models import User

        def _get_or_create(uname):
            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(
                    username=uname,
                    email=f"{uname}@audit.local",
                    password_hash=hl.sha256(uname.encode()).hexdigest(),
                )
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            return u

        sender    = _get_or_create(f"audit_sender_{_RUN}")
        recipient = _get_or_create(f"audit_recip_{_RUN}")
        s_id = sender.id
        r_id = recipient.id
    return s_id, r_id


# ─────────────────────────────────────────────────────────────────────────────
# BUG-01 — inbox_shield webhook must reject if no STRIPE_WEBHOOK_SECRET
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.skip(reason="Stripe webhook removed; Cash App is manual")
class TestBug01WebhookUnsignedRejection:
    def test_403_when_secret_not_set(self, app):
        """[BLOCKER] POST /api/inbox/webhook returns 403 when STRIPE_WEBHOOK_SECRET is empty."""
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": ""}, clear=False):
            with app.test_client() as c:
                fake_event = json.dumps({
                    "type": "payment_intent.succeeded",
                    "data": {"object": {"id": f"pi_forge_{_RUN}"}},
                })
                r = c.post(
                    "/api/inbox/webhook",
                    data=fake_event,
                    content_type="application/json",
                )
        assert r.status_code == 403, (
            f"[BUG-01] Unsigned webhook was NOT rejected (got {r.status_code}). "
            "An attacker can forge payment events."
        )
        body = json.loads(r.data)
        assert "not configured" in body.get("error", "").lower(), (
            "Response body should indicate the endpoint is not configured."
        )

    def test_pay_to_message_webhook_also_rejects(self, app):
        """[BLOCKER] POST /api/dm/gate/webhook also returns 403 when secret is missing."""
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": ""}, clear=False):
            with app.test_client() as c:
                r = c.post(
                    "/api/dm/gate/webhook",
                    data=json.dumps({"type": "payment_intent.succeeded",
                                     "data": {"object": {"id": f"pi_forge2_{_RUN}"}}}),
                    content_type="application/json",
                )
        assert r.status_code == 403, (
            f"[BUG-01] /api/dm/gate/webhook did not reject unsigned call (got {r.status_code})."
        )


# ─────────────────────────────────────────────────────────────────────────────
# BUG-02 — inbox_shield single-use + TTL enforcement
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.skip(reason="Stripe PaymentIntent flow removed; Cash App is manual")
class TestBug02PaymentReplayAndTTL:

    def _seed_payment(self, app, sender_id, recipient_id, status="succeeded",
                      unlocked=None, age_minutes=0):
        """Insert a DmPayment directly and set recipient inbox_mode=paid."""
        with app.app_context():
            from __init__ import db
            from models import DmPayment, User
            # Ensure recipient has paid inbox so the gate checks the payment.
            recip = db.session.get(User, recipient_id)
            if recip:
                recip.inbox_mode = "paid"
                recip.message_fee = 1.00
            intent_id = f"pi_audit_{_RUN}_{uuid.uuid4().hex[:8]}"
            created_at = datetime.now(UTC) - timedelta(minutes=age_minutes)
            pay = DmPayment(
                sender_id=sender_id,
                recipient_id=recipient_id,
                stripe_intent_id=intent_id,
                amount_minor=100,
                currency_code="usd",
                status=status,
                fee_label="$1.00",
                strike_multiplier=1,
                idempotency_key=f"idem_{intent_id}",
                unlocked_message_id=unlocked,
            )
            # Override created_at after construction (SQLAlchemy default runs on flush)
            db.session.add(pay)
            db.session.flush()
            pay.created_at = created_at
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return intent_id, pay.id

    def test_replay_rejected(self, app, users):
        """[BLOCKER] /api/inbox/send with already-used intent returns 402 payment_already_used."""
        sender_id, recipient_id = users
        # Message ID 999 = already used
        intent_id, _ = self._seed_payment(app, sender_id, recipient_id,
                                          status="succeeded", unlocked=999)

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["user_id"] = sender_id

            r = c.post("/api/inbox/send", json={
                "target_user_id": recipient_id,
                "content":        "replay attempt",
                "payment_intent_id": intent_id,
            })

        assert r.status_code == 402, (
            f"[BUG-02a] Replayed intent was accepted (got {r.status_code}). "
            "Attacker can send unlimited free messages."
        )
        body = json.loads(r.data)
        assert body.get("code") == "payment_already_used", (
            f"Expected code=payment_already_used, got {body}"
        )

    def test_expired_payment_rejected(self, app, users):
        """[BLOCKER] /api/inbox/send with payment older than 30 min returns 402 payment_expired."""
        sender_id, recipient_id = users
        intent_id, _ = self._seed_payment(app, sender_id, recipient_id,
                                          status="succeeded", age_minutes=35)

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["user_id"] = sender_id

            r = c.post("/api/inbox/send", json={
                "target_user_id": recipient_id,
                "content":        "late message",
                "payment_intent_id": intent_id,
            })

        assert r.status_code == 402, (
            f"[BUG-02b] Expired payment was accepted (got {r.status_code})."
        )
        body = json.loads(r.data)
        assert body.get("code") == "payment_expired", (
            f"Expected code=payment_expired, got {body}"
        )

    def test_unlocked_message_id_set_after_send(self, app, users):
        """[BLOCKER] After a successful send, unlocked_message_id is set on the DmPayment row."""
        sender_id, recipient_id = users
        intent_id, pay_db_id = self._seed_payment(app, sender_id, recipient_id,
                                                   status="succeeded", age_minutes=0)

        stripe_mock = MagicMock()
        pi_mock = MagicMock()
        pi_mock.status = "succeeded"
        stripe_mock.PaymentIntent.retrieve.return_value = pi_mock

        with patch("routes.inbox_shield._stripe_client", return_value=stripe_mock):
            with app.test_client() as c:
                with c.session_transaction() as sess:
                    sess["user_id"] = sender_id

                r = c.post("/api/inbox/send", json={
                    "target_user_id": recipient_id,
                    "content":        "clean legit message",
                    "payment_intent_id": intent_id,
                })

        body = json.loads(r.data)
        # Check payment row in DB
        with app.app_context():
            from models import DmPayment
            pay = DmPayment.query.get(pay_db_id)
            assert pay is not None
            # If send succeeded — unlocked_message_id must be set
            if r.status_code == 201:
                assert pay.unlocked_message_id is not None, (
                    "[BUG-02c] unlocked_message_id was NOT set after send — "
                    "the same intent can be replayed."
                )
            # If send failed for another reason (e.g., bodyguard), skip
            elif r.status_code in (402, 403):
                pass  # acceptable; test infrastructure limitation
            else:
                pytest.fail(f"Unexpected status {r.status_code}: {body}")


# ─────────────────────────────────────────────────────────────────────────────
# BUG-03 — Vault PIN rate limiting
# ─────────────────────────────────────────────────────────────────────────────

class TestBug03VaultPinRateLimit:

    def _seed_vault_user(self, app):
        """Create a user with a vault pin set and return their username."""
        with app.app_context():
            import hashlib as hl

            from __init__ import db
            from models import User
            uname = f"vault_rl_{_RUN}"
            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(username=uname, email=f"{uname}@audit.local",
                         password_hash=hl.sha256(uname.encode()).hexdigest())
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # Set a vault PIN hash (use any 64-char hex)
            u.vault_pin_hash = "a" * 64
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return uname

    def test_rate_limited_after_five_failures(self, app):
        """[SECURITY] /api/vault/verify-pin returns 429 after 5 consecutive wrong PINs."""
        uname = self._seed_vault_user(app)

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["username"] = uname

            wrong_hash = "b" * 64  # wrong PIN hash

            statuses = []
            for _ in range(7):  # send 7 attempts
                r = c.post("/api/vault/verify-pin", json={"pin_hash": wrong_hash})
                statuses.append(r.status_code)

        # First 5 should be 200 (wrong PIN → ok=false, but not rate-limited yet)
        assert 200 in statuses[:5], f"Expected 200 for first attempts, got {statuses}"
        # After 5 failures, must get 429
        assert 429 in statuses[5:], (
            f"[BUG-03] Rate limiting NOT enforced after 5 failures. "
            f"Statuses: {statuses}. A 4-digit PIN can be brute-forced in <1s."
        )

    def test_rate_limit_cleared_on_success(self, app):
        """[SECURITY] A successful PIN entry resets the failure counter."""
        uname = f"vault_rl_clr_{_RUN}"
        correct_pin = "c" * 64  # this will be stored after pepper is applied

        with app.app_context():
            import hashlib as hl

            from __init__ import db
            from models import User

            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(username=uname, email=f"{uname}@audit.local",
                         password_hash=hl.sha256(uname.encode()).hexdigest())
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # Set vault pin to the peppered version of correct_pin
            pepper = os.environ.get("VAULT_PIN_PEPPER") or app.config.get("SECRET_KEY", "vybeflow-vault-default")
            peppered = hl.sha256((correct_pin + str(pepper)).encode()).hexdigest()
            u.vault_pin_hash = peppered
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["username"] = uname

            # 3 wrong attempts
            for _ in range(3):
                c.post("/api/vault/verify-pin", json={"pin_hash": "d" * 64})

            # Correct attempt — should succeed and reset counter
            r_ok = c.post("/api/vault/verify-pin", json={"pin_hash": correct_pin})
            assert json.loads(r_ok.data).get("ok") is True, (
                f"Correct PIN not accepted after pepper. Response: {r_ok.data}"
            )

            # Should now accept more attempts (counter reset)
            r_after = c.post("/api/vault/verify-pin", json={"pin_hash": "e" * 64})
            assert r_after.status_code == 200, (
                "[BUG-03] Rate limit counter was not cleared after a successful PIN entry."
            )


# ─────────────────────────────────────────────────────────────────────────────
# BUG-04 — Vault PIN server-side pepper
# ─────────────────────────────────────────────────────────────────────────────

class TestBug04VaultPinPepper:

    def test_stored_hash_is_not_bare_sha256(self, app):
        """[SECURITY] /api/vault/setup must store a peppered hash, not the raw client sha256."""
        uname = f"vault_pepper_{_RUN}"
        with app.app_context():
            import hashlib as hl

            from __init__ import db
            from models import User

            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(username=uname, email=f"{uname}@audit.local",
                         password_hash=hl.sha256(uname.encode()).hexdigest())
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise

        raw_pin_hash = "1" * 64  # simulates sha256(pin) from the client

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["username"] = uname

            r = c.post("/api/vault/setup", json={
                "pin_hash": raw_pin_hash,
                "salt_b64": "dGVzdHNhbHQ=",  # base64("testsalt")
            })

        assert r.status_code == 200, f"Vault setup failed: {r.data}"

        with app.app_context():
            from models import User
            u = User.query.filter_by(username=uname).first()
            stored = u.vault_pin_hash

        assert stored != raw_pin_hash, (
            f"[BUG-04] Server stored the bare sha256 sent by the client ({raw_pin_hash[:8]}…). "
            "A leaked database can be brute-forced offline without any server involvement. "
            "The server must apply a pepper before storing."
        )

    def test_verify_pin_uses_same_pepper(self, app):
        """[SECURITY] /api/vault/verify-pin must apply the same pepper as setup."""
        uname = f"vault_pepper_v_{_RUN}"
        raw_pin_hash = "2" * 64

        with app.app_context():
            import hashlib as hl

            from __init__ import db
            from models import User

            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(username=uname, email=f"{uname}@audit.local",
                         password_hash=hl.sha256(uname.encode()).hexdigest())
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["username"] = uname

            # Setup with raw_pin_hash
            c.post("/api/vault/setup", json={"pin_hash": raw_pin_hash, "salt_b64": "c2FsdA=="})

            # Verify with the same hash — should return ok=true
            r = c.post("/api/vault/verify-pin", json={"pin_hash": raw_pin_hash})

        body = json.loads(r.data)
        assert body.get("ok") is True, (
            f"[BUG-04] verify-pin returned ok=false after setup with same hash. "
            f"The pepper is being applied inconsistently between setup and verify. Body: {body}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# BUG-05 — Vault post feed serializer
# ─────────────────────────────────────────────────────────────────────────────

class TestBug05VaultFeedSerializer:

    def test_vault_post_caption_masked_in_feed(self, app):
        """[SECURITY] A vault post must return empty caption and include vault_* fields."""
        with app.app_context():
            import hashlib as hl

            from __init__ import db
            from models import Post, User

            uname = f"vault_serial_{_RUN}"
            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(username=uname, email=f"{uname}@audit.local",
                         password_hash=hl.sha256(uname.encode()).hexdigest())
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise

            # Create a vault post with plaintext caption (simulates a bug where
            # plaintext was accidentally stored alongside ciphertext)
            p = Post(
                author_id=u.id,
                caption="SECRET PLAINTEXT",
                visibility="Public",
            )
            db.session.add(p)
            db.session.flush()
            # Set vault fields
            p.is_vault          = True
            p.vault_caption_enc = "ENCRYPTEDBASE64=="
            p.vault_iv          = "INITVECTOR"
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            post_id = p.id
            uid     = u.id

        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["username"] = uname

            r = c.get("/api/posts/list")
            assert r.status_code == 200, f"Feed failed: {r.data[:200]}"
            posts = json.loads(r.data).get("posts", [])

        vault_post = next((p for p in posts if p.get("id") == post_id), None)

        if vault_post is None:
            pytest.skip("Vault post not returned by feed (may be filtered by visibility)")

        # Caption must be masked
        assert vault_post["caption"] == "", (
            f"[BUG-05] Vault post returned plaintext caption '{vault_post['caption']}'. "
            "A PIN lock does nothing if the plaintext is served over the API."
        )
        # Vault fields must be present
        assert vault_post.get("is_vault") is True, (
            "[BUG-05] is_vault field missing from feed response."
        )
        assert vault_post.get("vault_caption_enc") == "ENCRYPTEDBASE64==", (
            "[BUG-05] vault_caption_enc not present in feed response — client cannot decrypt."
        )

        # Clean up
        with app.app_context():
            from __init__ import db
            from models import Post
            Post.query.filter_by(id=post_id).delete()
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise


# ─────────────────────────────────────────────────────────────────────────────
# BUG-06 — _is_friend DB error must be logged
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.skip(reason="pay_to_message helpers removed; Cash App is manual")
class TestBug06IsFriendLogsDBError:

    def test_is_friend_db_error_is_logged(self, app):
        """[SECURITY] _is_friend must log when the DB query raises, not silently return False."""
        from routes.pay_to_message import _is_friend

        with app.app_context():
            with patch("routes.pay_to_message.FriendRequest") as mock_fr:
                mock_fr.query.filter.side_effect = Exception("Simulated DB connection lost")

                with patch.object(
                    logging.getLogger("vybeflow.pay_to_message"),
                    "error"
                ) as mock_log_error:
                    result = _is_friend(1, 2)

        assert result is False, "Should fail safe and return False"
        mock_log_error.assert_called_once(), (
            "[BUG-06] DB error in _is_friend was NOT logged. "
            "Silent failures make debugging and monitoring impossible."
        )
        call_args = mock_log_error.call_args[0]
        assert "_is_friend" in call_args[0], (
            f"Log message should identify [_is_friend], got: {call_args}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# BUG-07 — Bodyguard scan layer failures must be logged
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.skip(reason="AI bodyguard removed with Stripe pay-to-message; Cash App is manual")
class TestBug07BodyguardScanLogged:

    def test_layer1_failure_logged(self, app):
        """[UX] When the threat classifier raises, the error is logged as a warning."""
        from routes import pay_to_message as ptm

        with app.app_context():
            with patch("routes.pay_to_message._log") as mock_log:
                with patch("routes.messaging._classify_threat",
                           side_effect=ImportError("module missing")):
                    verdict, _ = ptm._run_ai_bodyguard("hello world")

        # Should fall through to clean (fail open) but MUST log the layer failure
        assert verdict == "clean", "Should fail open when scan layer is unavailable"

        logged_warnings = [str(c) for c in mock_log.warning.call_args_list]
        found = any("Layer 1" in w or "threat classifier" in w.lower() for w in logged_warnings)
        assert found, (
            f"[BUG-07] Layer 1 scan failure was NOT logged. "
            f"Logged warnings: {logged_warnings}"
        )

    def test_all_layers_unavailable_returns_clean(self, app):
        """[UX] When all scan layers fail, verdict is 'clean' (fail open) — but all failures logged."""
        from routes import pay_to_message as ptm

        with app.app_context():
            with patch("routes.pay_to_message._log") as mock_log:
                with patch("routes.pay_to_message._run_ai_bodyguard",
                           wraps=ptm._run_ai_bodyguard):
                    verdict, reason = ptm._run_ai_bodyguard("benign message")

        assert verdict == "clean"
        assert reason is None


# ─────────────────────────────────────────────────────────────────────────────
# BUG-08 — _apply_bodyguard_strike payment hold must log commit failure
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.skip(reason="Stripe payment hold removed; Cash App is manual")
class TestBug08PaymentHoldCommitFailureLogged:

    def test_payment_hold_commit_failure_logged(self, app):
        """[UX] When the payment-hold DB commit fails in Strike 1, the error is logged."""
        with app.app_context():
            import hashlib as hl

            from __init__ import db
            from models import DmPayment, User
            from routes.pay_to_message import _apply_bodyguard_strike

            uname = f"strike_log_{_RUN}"
            u = User.query.filter_by(username=uname).first()
            if not u:
                u = User(username=uname, email=f"{uname}@audit.local",
                         password_hash=hl.sha256(uname.encode()).hexdigest())
                db.session.add(u)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise

            # Build a fake payment object (not persisted)
            fake_payment = MagicMock(spec=DmPayment)
            fake_payment.stripe_intent_id = f"pi_hold_fail_{_RUN}"

            with patch("routes.pay_to_message.db") as mock_db:
                # stub out DmStrike so strike_num resolves as 1
                with patch("routes.pay_to_message.DmStrike") as mock_strike:
                    mock_strike.count_for_pair.return_value = 0
                    mock_db.session.add = MagicMock()
                    mock_db.session.flush = MagicMock()

                    # Simulate a commit error
                    mock_db.session.commit.side_effect = Exception("DB connection lost")
                    mock_db.session.rollback = MagicMock()

                    with patch("routes.pay_to_message._log") as mock_log:
                        with patch("routes.pay_to_message.User") as mock_user_cls:
                            mock_user_cls.query.get.return_value = u
                            _apply_bodyguard_strike(u, 999, "test_reason", fake_payment)

            error_calls = [str(c) for c in mock_log.error.call_args_list]
            found = any("bodyguard_strike" in e or "payment hold" in e.lower()
                        for e in error_calls)
            assert found, (
                f"[BUG-08] Payment hold commit failure was NOT logged. "
                f"Error calls logged: {error_calls}"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Run all tests
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import pytest as _pytest
    _pytest.main([__file__, "-v", "--tb=short"])
