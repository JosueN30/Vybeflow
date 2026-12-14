"""GIF picker backend: search endpoint and posting a picked GIF."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash

from __init__ import db as _db
from app import create_app
from models import Post, User

GOOD_GIF = "https://media4.giphy.com/media/abc123/giphy.gif"


class TestGifPost(unittest.TestCase):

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
        self.user = User(
            username=f"user_{self._testMethodName}",
            email=f"{self._testMethodName}@test.local",
            password_hash=generate_password_hash("test-pass"),
        )
        _db.session.add(self.user)
        _db.session.commit()
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = self.user.id
            sess["username"] = self.user.username

    def tearDown(self):
        _db.session.rollback()
        _db.session.query(Post).delete()
        _db.session.query(User).delete()
        _db.session.commit()

    def test_search_returns_results_list(self):
        resp = self.client.get("/api/gif/search?q=cat")
        self.assertEqual(resp.status_code, 200)
        results = resp.get_json()["results"]
        self.assertTrue(results)
        self.assertTrue(all(r.get("url") for r in results))

    def test_gif_only_post_is_saved_as_gif(self):
        resp = self.client.post("/api/posts", data={"caption": "", "gif_url": GOOD_GIF})
        self.assertIn(resp.status_code, (200, 201), resp.get_data(as_text=True))
        post = Post.query.filter_by(author_id=self.user.id).one()
        self.assertEqual(post.media_type, "gif")
        self.assertEqual(post.media_url, GOOD_GIF)

    def test_non_gif_cdn_url_is_rejected(self):
        resp = self.client.post("/api/posts", data={"caption": "x", "gif_url": "https://evil.example/a.gif"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Post.query.filter_by(author_id=self.user.id).count(), 0)


if __name__ == "__main__":
    unittest.main()
