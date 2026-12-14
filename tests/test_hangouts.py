"""
tests/test_hangouts.py
======================
Hangout Rooms: persistent rooms, public/friends visibility, owner-only controls,
member-only chat, and the lobby page.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash

from __init__ import db as _db
from app import create_app
from models import FriendRequest, HangoutMember, HangoutMessage, HangoutRoom, User


def _make_user(username):
    u = User(
        username=username,
        email=f"{username}@test.local",
        password_hash=generate_password_hash("test-pass"),
    )
    _db.session.add(u)
    _db.session.flush()
    return u


class TestHangoutRooms(unittest.TestCase):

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
        tag = self._testMethodName
        self.owner = _make_user(f"owner_{tag}")
        self.member = _make_user(f"member_{tag}")
        self.stranger = _make_user(f"stranger_{tag}")
        self.friend = _make_user(f"friend_{tag}")
        _db.session.add(FriendRequest(sender_id=self.owner.id, receiver_id=self.friend.id, status="accepted"))
        _db.session.commit()

    def tearDown(self):
        _db.session.rollback()
        _db.session.query(HangoutMessage).delete()
        _db.session.query(HangoutMember).delete()
        _db.session.query(HangoutRoom).delete()
        _db.session.query(FriendRequest).delete()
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

    def _room(self, visibility="public", is_open=True):
        self._login(self.owner)
        r = self.client.post("/hangouts/api/rooms", json={
            "name": "Late night", "description": "chill", "visibility": visibility,
        })
        self.assertEqual(r.status_code, 201, r.get_json())
        room = _db.session.get(HangoutRoom, r.get_json()["id"])
        room.is_open = is_open
        _db.session.commit()
        return room

    # -- creation ------------------------------------------------------------

    def test_create_requires_login(self):
        self._logout()
        r = self.client.post("/hangouts/api/rooms", json={"name": "x"})
        self.assertEqual(r.status_code, 401)

    def test_create_validates_name_and_visibility(self):
        self._login(self.owner)
        self.assertEqual(self.client.post("/hangouts/api/rooms", json={"name": "  "}).status_code, 400)
        self.assertEqual(self.client.post("/hangouts/api/rooms", json={"name": "x" * 81}).status_code, 400)
        r = self.client.post("/hangouts/api/rooms", json={"name": "ok", "visibility": "everyone"})
        self.assertEqual(r.status_code, 400)

    def test_create_makes_owner_a_member_and_defaults_public(self):
        self._login(self.owner)
        r = self.client.post("/hangouts/api/rooms", json={"name": "Chill"})
        self.assertEqual(r.status_code, 201)
        body = r.get_json()["room"]
        self.assertEqual(body["visibility"], "public")
        self.assertTrue(body["is_owner"])
        self.assertTrue(body["is_member"])
        self.assertTrue(body["members"][0]["online"])

    def test_room_stays_open_without_auto_expiry(self):
        room = self._room()
        from datetime import UTC, datetime, timedelta
        room.created_at = datetime.now(UTC) - timedelta(days=30)
        _db.session.commit()
        self._login(self.stranger)
        r = self.client.get(f"/hangouts/api/rooms/{room.id}")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["room"]["is_open"])

    # -- visibility ----------------------------------------------------------

    def test_friends_only_room_hidden_from_strangers(self):
        room = self._room(visibility="friends")
        self._login(self.stranger)
        self.assertEqual(self.client.get(f"/hangouts/api/rooms/{room.id}").status_code, 404)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/join").status_code, 404)

    def test_friends_only_room_visible_to_owner_friend(self):
        room = self._room(visibility="friends")
        self._login(self.friend)
        self.assertEqual(self.client.get(f"/hangouts/api/rooms/{room.id}").status_code, 200)

    def test_public_room_visible_to_anyone(self):
        room = self._room()
        self._login(self.stranger)
        self.assertEqual(self.client.get(f"/hangouts/api/rooms/{room.id}").status_code, 200)

    def test_only_owner_can_change_visibility(self):
        room = self._room()
        self._login(self.member)
        self.client.post(f"/hangouts/api/rooms/{room.id}/join")
        r = self.client.post(f"/hangouts/api/rooms/{room.id}/visibility", json={"visibility": "friends"})
        self.assertEqual(r.status_code, 403)

        self._login(self.owner)
        r = self.client.post(f"/hangouts/api/rooms/{room.id}/visibility", json={"visibility": "friends"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["room"]["visibility"], "friends")

    # -- membership & closing -----------------------------------------------

    def test_join_and_leave(self):
        room = self._room()
        self._login(self.member)
        r = self.client.post(f"/hangouts/api/rooms/{room.id}/join")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["room"]["is_member"])
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/leave").status_code, 200)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/leave").status_code, 404)

    def test_heartbeat_requires_membership(self):
        room = self._room()
        self._login(self.stranger)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/heartbeat").status_code, 403)
        self._login(self.owner)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/heartbeat").status_code, 200)

    def test_only_owner_can_close_and_closed_room_refuses_join(self):
        room = self._room()
        self._login(self.member)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/close").status_code, 403)

        self._login(self.owner)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/close").status_code, 200)

        self._login(self.stranger)
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/join").status_code, 409)

    # -- chat ----------------------------------------------------------------

    def test_only_members_can_chat(self):
        room = self._room()
        self._login(self.stranger)
        r = self.client.post(f"/hangouts/api/rooms/{room.id}/messages", json={"body": "hi"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.get(f"/hangouts/api/rooms/{room.id}/messages").status_code, 403)

    def test_message_validation(self):
        room = self._room()
        self._login(self.owner)
        url = f"/hangouts/api/rooms/{room.id}/messages"
        self.assertEqual(self.client.post(url, json={"body": "   "}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"body": "x" * 501}).status_code, 400)

    def test_messages_listed_after_cursor(self):
        room = self._room()
        self._login(self.owner)
        url = f"/hangouts/api/rooms/{room.id}/messages"
        first = self.client.post(url, json={"body": "one"}).get_json()["message"]
        self.client.post(url, json={"body": "two"})
        items = self.client.get(f"{url}?after=0").get_json()["items"]
        self.assertEqual([m["body"] for m in items], ["one", "two"])
        items = self.client.get(f"{url}?after={first['id']}").get_json()["items"]
        self.assertEqual([m["body"] for m in items], ["two"])

    def test_closed_room_is_read_only(self):
        room = self._room()
        self._login(self.owner)
        self.client.post(f"/hangouts/api/rooms/{room.id}/messages", json={"body": "before"})
        self.client.post(f"/hangouts/api/rooms/{room.id}/close")
        self.assertEqual(self.client.post(f"/hangouts/api/rooms/{room.id}/messages", json={"body": "after"}).status_code, 409)
        r = self.client.get(f"/hangouts/api/rooms/{room.id}/messages")
        self.assertEqual([m["body"] for m in r.get_json()["items"]], ["before"])

    # -- page ----------------------------------------------------------------

    def test_lobby_requires_login(self):
        self._logout()
        self.assertEqual(self.client.get("/hangouts/").status_code, 302)

    def test_lobby_renders_and_hides_private_rooms(self):
        self._room(visibility="friends")
        self._login(self.stranger)
        r = self.client.get("/hangouts/")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("Hangout Rooms", html)
        self.assertNotIn("Late night", html)

        self._login(self.friend)
        html = self.client.get("/hangouts/").get_data(as_text=True)
        self.assertIn("Late night", html)


if __name__ == "__main__":
    unittest.main()
