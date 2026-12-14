"""
tests/test_feed_age.py
======================
Posts older than FEED_MAX_AGE_DAYS (default 30) drop out of the feed but stay in
the database, so profiles and Throwback Mode still have them.
"""

import os
import sys
import unittest
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash

from __init__ import db as _db
from app import create_app
from models import Post, User


def _days_ago(n):
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(days=n)


class TestFeedAgeCutoff(unittest.TestCase):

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
        self.app.config.pop("FEED_MAX_AGE_DAYS", None)
        self.client = self.app.test_client()
        self.user = User(
            username=f"user_{self._testMethodName}",
            email=f"{self._testMethodName}@test.local",
            password_hash=generate_password_hash("test-pass"),
        )
        _db.session.add(self.user)
        _db.session.commit()
        for caption, age in (("AGE_5", 5), ("AGE_29", 29), ("AGE_31", 31), ("AGE_90", 90)):
            _db.session.add(Post(author_id=self.user.id, caption=caption, created_at=_days_ago(age)))
        _db.session.commit()
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = self.user.id
            sess["username"] = self.user.username

    def tearDown(self):
        self.app.config.pop("FEED_MAX_AGE_DAYS", None)
        _db.session.rollback()
        _db.session.query(Post).delete()
        _db.session.query(User).delete()
        _db.session.commit()

    def _feed_captions(self):
        r = self.client.get("/api/posts/list?offset=0&limit=50")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        return {p.get("caption") for p in (data.get("posts") or data.get("items") or [])}

    def test_default_hides_posts_older_than_a_month(self):
        caps = self._feed_captions()
        self.assertIn("AGE_5", caps)
        self.assertIn("AGE_29", caps)
        self.assertNotIn("AGE_31", caps)
        self.assertNotIn("AGE_90", caps)

    def test_old_posts_are_kept_in_the_database(self):
        self._feed_captions()
        self.assertEqual(Post.query.count(), 4)
        self.assertEqual(Post.query.filter_by(caption="AGE_90").count(), 1)

    def test_old_posts_still_appear_in_throwback(self):
        r = self.client.get("/throwback/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"AGE_90", r.data)

    def test_setting_the_age_changes_the_cutoff(self):
        self.app.config["FEED_MAX_AGE_DAYS"] = 7
        caps = self._feed_captions()
        self.assertEqual(caps & {"AGE_5", "AGE_29", "AGE_31", "AGE_90"}, {"AGE_5"})

    def test_zero_turns_the_cutoff_off(self):
        self.app.config["FEED_MAX_AGE_DAYS"] = 0
        caps = self._feed_captions()
        self.assertEqual(caps & {"AGE_5", "AGE_29", "AGE_31", "AGE_90"}, {"AGE_5", "AGE_29", "AGE_31", "AGE_90"})

    def test_bad_setting_falls_back_to_thirty_days(self):
        self.app.config["FEED_MAX_AGE_DAYS"] = "not-a-number"
        caps = self._feed_captions()
        self.assertIn("AGE_29", caps)
        self.assertNotIn("AGE_31", caps)

    def test_filter_apis_also_skip_old_posts(self):
        old_id = Post.query.filter_by(caption="AGE_90").first().id
        new_id = Post.query.filter_by(caption="AGE_5").first().id
        r = self.client.post("/api/feed/smart-filter", json={"filter": "all"})
        self.assertEqual(r.status_code, 200)
        ids = r.get_json()["post_ids"]
        self.assertIn(new_id, ids)
        self.assertNotIn(old_id, ids)
        r = self.client.post("/api/feed/vibe-filter", json={"vibe": "all"})
        ids = r.get_json()["posts"]
        self.assertIn(new_id, ids)
        self.assertNotIn(old_id, ids)


if __name__ == "__main__":
    unittest.main()
