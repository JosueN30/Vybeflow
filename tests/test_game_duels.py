"""
tests/test_game_duels.py
=========================
1v1 game duel API: friends-only challenges, accept/decline, score submission,
and winner resolution once both players have submitted.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.security import generate_password_hash

from __init__ import db as _db
from app import create_app
from models import FriendRequest, Game, GameDuel, User, VybePulse


def _make_user(username):
    u = User(
        username=username,
        email=f"{username}@test.local",
        password_hash=generate_password_hash("test-pass"),
    )
    _db.session.add(u)
    _db.session.flush()
    return u


class TestGameDuels(unittest.TestCase):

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
        self.alice = _make_user(f"alice_{self._testMethodName}")
        self.bob = _make_user(f"bob_{self._testMethodName}")
        self.eve = _make_user(f"eve_{self._testMethodName}")
        self.game = Game(owner_id=self.alice.id, title="Snake", play_url="/games/snake")
        _db.session.add(self.game)
        _db.session.add(FriendRequest(sender_id=self.alice.id, receiver_id=self.bob.id, status="accepted"))
        _db.session.commit()

    def tearDown(self):
        _db.session.rollback()
        _db.session.query(VybePulse).delete()
        _db.session.query(GameDuel).delete()
        _db.session.query(FriendRequest).delete()
        _db.session.query(Game).delete()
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

    def _challenge(self, by, opponent_id, game_id=None):
        self._login(by)
        return self.client.post(
            f"/api/games/{game_id or self.game.id}/duels",
            json={"opponent_id": opponent_id},
        )

    def test_requires_auth(self):
        self._logout()
        res = self.client.post(f"/api/games/{self.game.id}/duels", json={"opponent_id": self.bob.id})
        self.assertEqual(res.status_code, 401)

    def test_only_friends_can_be_challenged(self):
        res = self._challenge(self.alice, self.eve.id)
        self.assertEqual(res.status_code, 403)

    def test_cannot_duel_yourself(self):
        res = self._challenge(self.alice, self.alice.id)
        self.assertEqual(res.status_code, 400)

    def test_challenge_creates_pending_duel_and_notifies_opponent(self):
        res = self._challenge(self.alice, self.bob.id)
        self.assertEqual(res.status_code, 201)
        duel = _db.session.get(GameDuel, res.get_json()["id"])
        self.assertEqual(duel.status, "pending")
        pulse = VybePulse.query.filter_by(recipient_id=self.bob.id, type="duel").first()
        self.assertIsNotNone(pulse)

    def test_duplicate_open_duel_is_rejected(self):
        self.assertEqual(self._challenge(self.alice, self.bob.id).status_code, 201)
        self.assertEqual(self._challenge(self.bob, self.alice.id).status_code, 409)

    def test_only_opponent_can_respond(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.alice)
        res = self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": True})
        self.assertEqual(res.status_code, 403)

    def test_decline_blocks_scoring(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.bob)
        res = self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": False})
        self.assertEqual(res.get_json()["status"], "declined")
        res = self.client.post(f"/api/duels/{duel_id}/score", json={"score": 10})
        self.assertEqual(res.status_code, 409)

    def test_full_duel_resolves_winner(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.bob)
        self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": True})

        self._login(self.alice)
        res = self.client.post(f"/api/duels/{duel_id}/score", json={"score": 120})
        self.assertEqual(res.get_json()["status"], "accepted")

        self._login(self.bob)
        res = self.client.post(f"/api/duels/{duel_id}/score", json={"score": 80})
        body = res.get_json()
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["winner_id"], self.alice.id)

        duel = _db.session.get(GameDuel, duel_id)
        self.assertEqual(duel.challenger_score, 120)
        self.assertEqual(duel.opponent_score, 80)
        self.assertIsNotNone(duel.completed_at)

    def test_tie_has_no_winner(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.bob)
        self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": True})
        self._login(self.alice)
        self.client.post(f"/api/duels/{duel_id}/score", json={"score": 50})
        self._login(self.bob)
        body = self.client.post(f"/api/duels/{duel_id}/score", json={"score": 50}).get_json()
        self.assertEqual(body["status"], "completed")
        self.assertIsNone(body["winner_id"])

    def test_cannot_submit_twice(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.bob)
        self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": True})
        self._login(self.alice)
        self.client.post(f"/api/duels/{duel_id}/score", json={"score": 5})
        res = self.client.post(f"/api/duels/{duel_id}/score", json={"score": 9})
        self.assertEqual(res.status_code, 409)

    def test_invalid_scores_rejected(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.bob)
        self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": True})
        self._login(self.alice)
        for bad in (-1, "5", True, 10_000_001, None):
            res = self.client.post(f"/api/duels/{duel_id}/score", json={"score": bad})
            self.assertEqual(res.status_code, 400, msg=f"score={bad!r}")

    def test_non_participant_cannot_score(self):
        duel_id = self._challenge(self.alice, self.bob.id).get_json()["id"]
        self._login(self.bob)
        self.client.post(f"/api/duels/{duel_id}/respond", json={"accept": True})
        self._login(self.eve)
        res = self.client.post(f"/api/duels/{duel_id}/score", json={"score": 1})
        self.assertEqual(res.status_code, 403)

    def test_list_shows_only_my_duels(self):
        self._challenge(self.alice, self.bob.id)
        self._login(self.eve)
        items = self.client.get("/api/duels").get_json()["items"]
        self.assertEqual(items, [])
        self._login(self.bob)
        items = self.client.get("/api/duels").get_json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["game_title"], "Snake")

    def test_ensure_builtin_game_is_idempotent_and_validated(self):
        self._login(self.alice)
        first = self.client.post("/api/games/builtin", json={"key": "snake", "title": "Snake Classic"})
        self.assertEqual(first.status_code, 200)
        game_id = first.get_json()["id"]
        second = self.client.post("/api/games/builtin", json={"key": "snake", "title": "Snake Classic"})
        self.assertEqual(second.get_json()["id"], game_id)
        game = _db.session.get(Game, game_id)
        self.assertEqual(game.play_url, "/games?play=snake")
        bad = self.client.post("/api/games/builtin", json={"key": "../admin", "title": "x"})
        self.assertEqual(bad.status_code, 400)
        self._logout()
        anon = self.client.post("/api/games/builtin", json={"key": "snake", "title": "Snake"})
        self.assertEqual(anon.status_code, 401)

    def test_ensured_game_can_be_challenged(self):
        self._login(self.alice)
        game_id = self.client.post("/api/games/builtin", json={"key": "tetris", "title": "Tetris"}).get_json()["id"]
        res = self.client.post(f"/api/games/{game_id}/duels", json={"opponent_id": self.bob.id})
        self.assertEqual(res.status_code, 201)

    def test_list_returns_viewer_id(self):
        self._challenge(self.alice, self.bob.id)
        self._login(self.bob)
        self.assertEqual(self.client.get("/api/duels").get_json()["viewer_id"], self.bob.id)

    def test_games_page_renders_duel_arena(self):
        res = self.client.get("/games")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="duel-arena"', html)
        self.assertIn('name="csrf-token"', html)


if __name__ == "__main__":
    unittest.main()
