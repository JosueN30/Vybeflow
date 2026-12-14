"""
tests/test_streetwear_throwback.py
==================================
Digital Streetwear (claim, drops, equip), Throwback Mode (toggle, on-this-day,
oldest posts) and MP4/WebM animated avatar helpers.
"""

import os
import sys
import unittest
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash

from __init__ import db as _db
from app import create_app
from models import Post, StreetwearItem, User, UserStreetwear


def _make_user(username):
    u = User(
        username=username,
        email=f"{username}@test.local",
        password_hash=generate_password_hash("test-pass"),
    )
    _db.session.add(u)
    _db.session.flush()
    return u


class _Base(unittest.TestCase):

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
        _db.create_all()

    @classmethod
    def tearDownClass(cls):
        _db.session.remove()
        _db.drop_all()
        cls.ctx.pop()

    def setUp(self):
        self.client = self.app.test_client()
        self.user = _make_user(f"user_{self._testMethodName}")
        _db.session.commit()

    def tearDown(self):
        _db.session.rollback()
        _db.session.query(UserStreetwear).delete()
        _db.session.query(Post).delete()
        _db.session.query(User).delete()
        _db.session.commit()

    def _login(self, user):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = user.id
            sess["username"] = user.username

    def _logout(self):
        with self.client.session_transaction() as sess:
            sess.clear()

    def _set_drop_window(self, slug, start, end):
        from routes.streetwear import _ensure_catalog
        _ensure_catalog()
        item = StreetwearItem.query.filter_by(slug=slug).first()
        item.drop_starts_at = start
        item.drop_ends_at = end
        _db.session.commit()


class TestStreetwear(_Base):

    def test_page_redirects_when_logged_out(self):
        r = self.client.get("/streetwear/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

    def test_page_renders_catalog_for_logged_in_user(self):
        self._login(self.user)
        r = self.client.get("/streetwear/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Digital Streetwear", r.data)
        self.assertIn(b"Court Runners", r.data)

    def test_claim_free_item_then_duplicate_is_rejected(self):
        self._login(self.user)
        r = self.client.post("/streetwear/api/claim/court-runners")
        self.assertEqual(r.status_code, 201, r.get_json())
        r = self.client.post("/streetwear/api/claim/court-runners")
        self.assertEqual(r.status_code, 409)

    def test_claim_requires_login(self):
        r = self.client.post("/streetwear/api/claim/court-runners")
        self.assertEqual(r.status_code, 401)

    def test_claim_unknown_item_is_404(self):
        self._login(self.user)
        r = self.client.post("/streetwear/api/claim/does-not-exist")
        self.assertEqual(r.status_code, 404)

    def test_drop_blocked_outside_window(self):
        now = datetime.now(UTC).replace(tzinfo=None)
        self._set_drop_window("midnight-air-drop", now - timedelta(days=30), now - timedelta(days=1))
        self._login(self.user)
        r = self.client.post("/streetwear/api/claim/midnight-air-drop")
        self.assertEqual(r.status_code, 403)

        self._set_drop_window("midnight-air-drop", now + timedelta(days=1), now + timedelta(days=30))
        r = self.client.post("/streetwear/api/claim/midnight-air-drop")
        self.assertEqual(r.status_code, 403)

    def test_drop_claimable_inside_window(self):
        now = datetime.now(UTC).replace(tzinfo=None)
        self._set_drop_window("tour-jacket-001", now - timedelta(days=1), now + timedelta(days=1))
        self._login(self.user)
        r = self.client.post("/streetwear/api/claim/tour-jacket-001")
        self.assertEqual(r.status_code, 201, r.get_json())

    def test_equip_requires_claim(self):
        self._login(self.user)
        r = self.client.post("/streetwear/api/equip/silver-rope")
        self.assertEqual(r.status_code, 403)

    def test_equip_toggles_and_replaces_same_category(self):
        self._login(self.user)
        self.client.post("/streetwear/api/claim/silver-rope")
        self.client.post("/streetwear/api/claim/gold-cuban")

        r = self.client.post("/streetwear/api/equip/silver-rope")
        self.assertTrue(r.get_json()["equipped"])

        r = self.client.post("/streetwear/api/equip/gold-cuban")
        self.assertTrue(r.get_json()["equipped"])

        silver = UserStreetwear.query.join(StreetwearItem).filter(
            StreetwearItem.slug == "silver-rope", UserStreetwear.user_id == self.user.id).first()
        self.assertFalse(silver.equipped)

        r = self.client.post("/streetwear/api/equip/gold-cuban")
        self.assertFalse(r.get_json()["equipped"])


class TestThrowbackMode(_Base):

    def test_page_redirects_when_logged_out(self):
        r = self.client.get("/throwback/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

    def test_toggle_flips_and_accepts_explicit_value(self):
        self._login(self.user)
        r = self.client.post("/throwback/api/toggle")
        self.assertTrue(r.get_json()["enabled"])
        r = self.client.post("/throwback/api/toggle", json={"enabled": False})
        self.assertFalse(r.get_json()["enabled"])
        _db.session.refresh(self.user)
        self.assertFalse(self.user.throwback_mode)

    def test_toggle_requires_login(self):
        r = self.client.post("/throwback/api/toggle")
        self.assertEqual(r.status_code, 401)

    def test_retro_class_applied_when_enabled(self):
        self.user.throwback_mode = True
        _db.session.commit()
        self._login(self.user)
        r = self.client.get("/throwback/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"retro-2011", r.data)

    def test_on_this_day_shows_post_from_past_year(self):
        today = datetime.now(UTC)
        try:
            old_date = today.replace(year=today.year - 2)
        except ValueError:  # Feb 29
            old_date = today.replace(year=today.year - 2, day=28)
        _db.session.add(Post(author_id=self.user.id, caption="MEMORY_POST_TEXT", created_at=old_date))
        _db.session.commit()
        self._login(self.user)
        r = self.client.get("/throwback/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"MEMORY_POST_TEXT", r.data)
        self.assertIn(b"Your oldest posts", r.data)

    def test_tracks_link_to_youtube_search(self):
        self._login(self.user)
        r = self.client.get("/throwback/")
        self.assertIn(b"youtube.com/results", r.data)


class TestAnimatedAvatarHelpers(_Base):

    def test_media_is_video_filter(self):
        fn = self.app.jinja_env.filters["media_is_video"]
        self.assertTrue(fn("/static/uploads/a.mp4"))
        self.assertTrue(fn("/static/uploads/a.WEBM?v=2"))
        self.assertFalse(fn("/static/uploads/a.gif"))
        self.assertFalse(fn("/static/uploads/a.png"))
        self.assertFalse(fn(None))


class TestAvatarRemoveAndUpload(_Base):

    def test_remove_avatar_clears_saved_picture(self):
        self.user.avatar_url = "/static/uploads/avatars/old.png"
        _db.session.commit()
        self._login(self.user)
        r = self.client.post("/settings", data={
            "_form_type": "profile", "display_name": self.user.username, "remove_avatar": "1",
        })
        self.assertIn(r.status_code, (200, 302))
        _db.session.refresh(self.user)
        self.assertIsNone(self.user.avatar_url)

    def test_settings_page_shows_remove_button_only_when_avatar_set(self):
        self._login(self.user)
        r = self.client.get("/settings")
        self.assertNotIn(b'id="avatar-remove-btn"', r.data)
        self.user.avatar_url = "/static/uploads/avatars/old.png"
        _db.session.commit()
        r = self.client.get("/settings")
        self.assertIn(b'id="avatar-remove-btn"', r.data)
        self.assertIn(b'name="remove_avatar"', r.data)


if __name__ == "__main__":
    unittest.main()
