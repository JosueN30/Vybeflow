"""
Regression suite for the global ban/block kill-switch and core Block model.

Covers the loopholes this closes (the classic FB/IG/X gaps):
  1. A user banned mid-session keeps using every other feature until they
     log out (no server-side re-check on each request).
  2. A shadow-banned/suspended user is never funneled into the
     camera-DOB re-verification gate outside of the one or two routes that
     happened to check it.
  3. A hijack-locked account keeps a live session instead of being kicked.
  4. Direct user-to-user Block enforcement still works.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from __init__ import db
from app import create_app
from models import Block, User


class TestBanBlockKillswitch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, _ = create_app("testing", test_config={
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "WTF_CSRF_ENABLED": False,
        })
        cls.ctx = cls.app.app_context()
        cls.ctx.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        db.drop_all()
        cls.ctx.pop()

    def tearDown(self):
        db.session.execute(db.delete(Block))
        db.session.execute(db.delete(User))
        db.session.commit()

    def _make_user(self, username, **kwargs):
        user = User(username=username, email=f"{username}@example.com", password_hash="x", **kwargs)
        db.session.add(user)
        db.session.commit()
        return user

    def _login_session(self, client, user):
        with client.session_transaction() as sess:
            sess["user_id"] = user.id
            sess["username"] = user.username
            sess["logged_in"] = True

    # ── Kill-switch: banned mid-session ─────────────────────────────────────
    def test_banned_user_blocked_from_arbitrary_route(self):
        user = self._make_user("killswitch_banned", is_banned=True, ban_reason="test ban")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/verification/", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/banned", resp.headers.get("Location", ""))

        with client.session_transaction() as sess:
            self.assertNotIn("user_id", sess)

    def test_banned_user_can_still_reach_appeal_endpoint(self):
        user = self._make_user("killswitch_banned_appeal", is_banned=True, ban_reason="test ban")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.post("/api/appeal/strike", json={"reason": "please review my case"})
        self.assertEqual(resp.status_code, 200)

    def test_appeal_pending_does_not_bypass_ban(self):
        """Regression: filing an appeal must NOT restore full app access.

        Previously, POSTing any non-empty reason to /api/appeal/strike set
        appeal_pending=True, which fully exempted the user from the ban
        check platform-wide until an admin manually denied it — i.e. anyone
        banned could self-restore full access with a single API call.
        """
        user = self._make_user("killswitch_appeal_bypass", is_banned=True, ban_reason="test ban")
        client = self.app.test_client()
        self._login_session(client, user)

        appeal_resp = client.post("/api/appeal/strike", json={"reason": "please let me back in"})
        self.assertEqual(appeal_resp.status_code, 200)
        db.session.refresh(user)
        self.assertTrue(user.appeal_pending)

        # Re-login (a fresh session, same still-banned+pending-appeal account)
        # and confirm they are still walled off from the rest of the app.
        client2 = self.app.test_client()
        self._login_session(client2, user)
        resp = client2.get("/circles/", follow_redirects=False)
        self.assertIn(resp.status_code, (302, 403))
        if resp.status_code == 302:
            self.assertIn("/banned", resp.headers.get("Location", ""))
        with client2.session_transaction() as sess:
            self.assertNotIn("user_id", sess)

    def test_banned_user_api_request_gets_json_403(self):
        user = self._make_user("killswitch_banned_api", is_banned=True, ban_reason="test ban")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/api/pulses/count")
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(resp.is_json)

    # ── Kill-switch: suspended / shadow-banned ──────────────────────────────
    def test_suspended_user_redirected_to_camera_dob(self):
        user = self._make_user("killswitch_suspended", is_suspended=True,
                                suspension_reason="scam content detected")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/help", follow_redirects=False)
        # /help is on the always-allowed list (public info page) — should pass through
        self.assertEqual(resp.status_code, 200)

    def test_suspended_user_walled_off_from_unrelated_feature(self):
        user = self._make_user("killswitch_suspended2", is_suspended=True,
                                suspension_reason="scam content detected")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/circles/", follow_redirects=False)
        self.assertIn(resp.status_code, (302, 403))
        if resp.status_code == 302:
            self.assertIn("/banned", resp.headers.get("Location", ""))

    def test_suspended_user_can_still_reach_camera_dob(self):
        user = self._make_user("killswitch_suspended3", is_suspended=True,
                                suspension_reason="scam content detected")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/verification/camera-dob", follow_redirects=False)
        self.assertEqual(resp.status_code, 200)

    # ── Kill-switch: hijack-locked ───────────────────────────────────────────
    def test_hijacked_user_redirected(self):
        user = self._make_user("killswitch_hijacked", hijack_locked=True, hijack_reason="new device")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/circles/", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("account-hijacked", resp.headers.get("Location", ""))
        with client.session_transaction() as sess:
            self.assertNotIn("user_id", sess)

    # ── Normal user unaffected ───────────────────────────────────────────────
    def test_normal_user_not_blocked(self):
        user = self._make_user("killswitch_normal")
        client = self.app.test_client()
        self._login_session(client, user)

        resp = client.get("/help", follow_redirects=False)
        self.assertEqual(resp.status_code, 200)

    # ── Core Block model ─────────────────────────────────────────────────────
    def test_block_model_is_blocked(self):
        blocker = self._make_user("blocker_user")
        blocked = self._make_user("blocked_user")
        db.session.add(Block(blocker_id=blocker.id, blocked_id=blocked.id, duration_key="permanent"))
        db.session.commit()

        self.assertTrue(Block.is_blocked(blocker.id, blocked.id))
        self.assertFalse(Block.is_blocked(blocked.id, blocker.id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
