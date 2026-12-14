"""
tests/test_text_color.py
========================
Custom text color: validation rules, saving from the profile form, and the
value reaching the profile bio and the posts API.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash

from __init__ import db as _db
from app import create_app
from models import Post, User
from utils.text_color import contrast_on_dark, normalize_text_color


class TestNormalizeTextColor(unittest.TestCase):

    def test_valid_light_color_is_accepted_and_lowercased(self):
        self.assertEqual(normalize_text_color("#FF9A3D"), ("#ff9a3d", None))

    def test_surrounding_whitespace_is_trimmed(self):
        self.assertEqual(normalize_text_color("  #ffffff "), ("#ffffff", None))

    def test_empty_clears_the_color(self):
        self.assertEqual(normalize_text_color(""), (None, None))
        self.assertEqual(normalize_text_color(None), (None, None))

    def test_bad_formats_are_rejected(self):
        for bad in ("red", "#fff", "#gggggg", "ff9a3d", "#ff9a3d;x", "javascript:1", "#ff9a3dd"):
            color, err = normalize_text_color(bad)
            self.assertIsNone(color, bad)
            self.assertIsNotNone(err, bad)

    def test_too_dark_colors_are_rejected(self):
        for dark in ("#000000", "#1a0d03", "#0000ff", "#333333"):
            color, err = normalize_text_color(dark)
            self.assertIsNone(color, dark)
            self.assertIn("too dark", err)

    def test_all_preset_swatches_are_readable(self):
        for c in ("#ffffff", "#ff9a3d", "#ffd166", "#7cf29c", "#5ee7ff", "#ff7eb6", "#c89cff", "#ff6b6b"):
            self.assertEqual(normalize_text_color(c), (c, None), c)

    def test_white_has_more_contrast_than_orange(self):
        self.assertGreater(contrast_on_dark("#ffffff"), contrast_on_dark("#ff9a3d"))


class TestTextColorEndToEnd(unittest.TestCase):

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

    def _save(self, value):
        return self.client.post("/settings", data={
            "_form_type": "profile", "display_name": self.user.username, "text_color": value,
        })

    def test_saving_a_valid_color_persists_it(self):
        self._save("#7CF29C")
        _db.session.refresh(self.user)
        self.assertEqual(self.user.text_color, "#7cf29c")

    def test_dark_color_is_not_saved_and_keeps_the_old_one(self):
        self.user.text_color = "#ffffff"
        _db.session.commit()
        self._save("#000000")
        _db.session.refresh(self.user)
        self.assertEqual(self.user.text_color, "#ffffff")

    def test_garbage_value_is_not_saved(self):
        self._save("url(javascript:alert(1))")
        _db.session.refresh(self.user)
        self.assertIsNone(self.user.text_color)

    def test_empty_value_resets_to_default(self):
        self.user.text_color = "#ff9a3d"
        _db.session.commit()
        self._save("")
        _db.session.refresh(self.user)
        self.assertIsNone(self.user.text_color)

    def test_other_forms_without_the_field_leave_color_untouched(self):
        self.user.text_color = "#ff9a3d"
        _db.session.commit()
        self.client.post("/settings", data={"_form_type": "profile", "display_name": self.user.username})
        _db.session.refresh(self.user)
        self.assertEqual(self.user.text_color, "#ff9a3d")

    def test_profile_bio_gets_the_color(self):
        self.user.text_color = "#5ee7ff"
        self.user.bio = "hello bio"
        _db.session.commit()
        r = self.client.get("/account")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"vf-has-text-color", r.data)
        self.assertIn(b"--vf-author-text:#5ee7ff", r.data)

    def test_profile_without_color_has_no_override(self):
        r = self.client.get("/account")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(b"--vf-author-text:#", r.data)

    def test_profile_form_shows_the_text_color_controls(self):
        r = self.client.get("/account")
        self.assertIn(b'name="text_color"', r.data)
        self.assertIn(b'id="vf-text-color-pick"', r.data)
        self.assertIn(b'id="vf-text-presets"', r.data)

    def test_settings_page_shows_text_color_controls_and_saved_value(self):
        self.user.text_color = "#ff7eb6"
        _db.session.commit()
        r = self.client.get("/settings")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'name="text_color"', r.data)
        self.assertIn(b'id="st-text-color-pick"', r.data)
        self.assertIn(b'value="#ff7eb6"', r.data)

    def test_settings_form_without_form_type_saves_text_color(self):
        self.client.post("/settings", data={"display_name": self.user.username, "text_color": "#ffd166"})
        _db.session.refresh(self.user)
        self.assertEqual(self.user.text_color, "#ffd166")

    def test_posts_api_includes_author_text_color(self):
        self.user.text_color = "#ffd166"
        _db.session.add(Post(author_id=self.user.id, caption="colored words"))
        _db.session.commit()
        r = self.client.get("/api/posts/list?offset=0&limit=12")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        posts = data.get("posts") or data.get("items") or []
        mine = [p for p in posts if p.get("caption") == "colored words"]
        self.assertTrue(mine, "post not returned by the API")
        self.assertEqual(mine[0].get("author_text_color"), "#ffd166")


if __name__ == "__main__":
    unittest.main()
