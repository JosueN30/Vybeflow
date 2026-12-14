"""
tests/test_dm_unlock_flow.py
End-to-end test for the Cash App paid-DM unlock flow.

Flow under test:
  paid inbox -> 402 -> declare Cash App txn ID -> admin approves
  -> one DM delivered -> unlock consumed -> next DM blocked again.
"""

import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _make_app():
    from app import create_app
    app, _ = create_app(test_config={
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
    })
    return app


class DmUnlockFlowTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = _make_app()
        cls.client = cls.app.test_client()

    def setUp(self):
        from __init__ import db
        from models import User

        self.ctx = self.app.app_context()
        self.ctx.push()
        run = uuid.uuid4().hex[:8]

        def make_user(name, **kw):
            u = User(username=f"{name}_{run}", email=f"{name}_{run}@test.local",
                     password_hash="test-only-not-a-real-hash")
            for k, v in kw.items():
                setattr(u, k, v)
            db.session.add(u)
            db.session.commit()
            return u

        self.admin = make_user("admin", is_admin=True)
        self.target = make_user("target", inbox_mode="paid", message_fee=1.0,
                                cash_app_tag="$TargetTag")
        self.sender = make_user("sender")
        self.other = make_user("other")

    def tearDown(self):
        from __init__ import db
        db.session.rollback()
        self.ctx.pop()

    def _login(self, user):
        with self.client.session_transaction() as s:
            s["username"] = user.username
            s["user_id"] = user.id

    def _send(self, user, content="hello"):
        self._login(user)
        return self.client.post("/api/inbox/send", json={
            "target_user_id": self.target.id,
            "content": content,
        })

    def _declare(self, user, ref):
        self._login(user)
        return self.client.post("/api/dm/unlock/declare", json={
            "target_user_id": self.target.id,
            "cashapp_ref": ref,
        })

    def _verify(self, admin, unlock_id, action):
        self._login(admin)
        return self.client.post(f"/api/admin/dm-unlocks/{unlock_id}/verify",
                                json={"action": action})

    def test_full_unlock_cycle(self):
        ref = f"CA{uuid.uuid4().hex[:10]}"

        # 1. Paid inbox with no unlock is blocked and shows the Cash App tag.
        r = self._send(self.sender)
        self.assertEqual(r.status_code, 402, r.get_json())
        self.assertEqual(r.get_json()["code"], "payment_required")
        self.assertEqual(r.get_json()["cash_app_tag"], "$TargetTag")
        self.assertEqual(r.get_json()["amount_cents"], 100)

        # 2. Sender declares the Cash App transaction ID.
        r = self._declare(self.sender, ref)
        self.assertEqual(r.status_code, 201, r.get_json())
        unlock_id = r.get_json()["unlock_id"]

        # 3. Still blocked while pending.
        r = self._send(self.sender)
        self.assertEqual(r.status_code, 402)

        # 4. Admin sees it in the pending queue.
        self._login(self.admin)
        r = self.client.get("/api/admin/dm-unlocks?status=pending")
        self.assertEqual(r.status_code, 200)
        self.assertIn(unlock_id, [i["id"] for i in r.get_json()["items"]])

        # 5. Admin approves.
        r = self._verify(self.admin, unlock_id, "approve")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["unlock"]["status"], "verified")

        # 6. The first DM goes through and uses the unlock.
        r = self._send(self.sender, "first paid message")
        self.assertEqual(r.status_code, 201, r.get_json())
        self.assertTrue(r.get_json()["paid"])

        # 7. The unlock is single-use, so the next DM is blocked.
        r = self._send(self.sender, "second message")
        self.assertEqual(r.status_code, 402)

        # 8. The same transaction ID cannot be reused by another sender.
        r = self._declare(self.other, ref)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "duplicate_ref")

    def test_reject_keeps_inbox_locked(self):
        r = self._declare(self.sender, f"REJ{uuid.uuid4().hex[:8]}")
        unlock_id = r.get_json()["unlock_id"]
        r = self._verify(self.admin, unlock_id, "reject")
        self.assertEqual(r.status_code, 200)
        r = self._send(self.sender)
        self.assertEqual(r.status_code, 402)

    def test_non_admin_cannot_verify(self):
        r = self._declare(self.sender, f"NA{uuid.uuid4().hex[:8]}")
        unlock_id = r.get_json()["unlock_id"]
        r = self._verify(self.sender, unlock_id, "approve")
        self.assertEqual(r.status_code, 403)
        r = self._send(self.sender)
        self.assertEqual(r.status_code, 402)

    def test_invalid_ref_rejected(self):
        r = self._declare(self.sender, "bad ref!!")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "invalid_ref")

    def _tip(self, user, amount, ref):
        self._login(user)
        return self.client.post("/api/tips/declare", json={
            "target_username": self.target.username,
            "amount": amount,
            "cashapp_ref": ref,
        })

    def _set_tip_unlocks(self, enabled):
        from __init__ import db
        self.target.tip_unlocks_dm = enabled
        db.session.commit()

    def test_tip_unlocks_one_dm_when_creator_enabled(self):
        self._set_tip_unlocks(True)
        r = self._tip(self.sender, 5, f"TIP{uuid.uuid4().hex[:8]}")
        self.assertEqual(r.status_code, 201, r.get_json())
        tip_id = r.get_json()["tip_id"]

        # Pending tips do not unlock anything yet.
        self.assertEqual(self._send(self.sender).status_code, 402)

        r = self._verify(self.admin, tip_id, "approve")
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["unlock"]["purpose"], "tip")

        self.assertEqual(self._send(self.sender, "tipped hello").status_code, 201)
        self.assertEqual(self._send(self.sender, "again").status_code, 402)

    def test_tip_does_not_unlock_when_creator_disabled(self):
        self._set_tip_unlocks(False)
        r = self._tip(self.sender, 5, f"OFF{uuid.uuid4().hex[:8]}")
        self.assertEqual(r.status_code, 201)
        self._verify(self.admin, r.get_json()["tip_id"], "approve")
        self.assertEqual(self._send(self.sender).status_code, 402)

    def test_tip_below_message_fee_does_not_unlock(self):
        self._set_tip_unlocks(True)
        self.target.message_fee = 5.0
        from __init__ import db
        db.session.commit()
        r = self._tip(self.sender, 2, f"LOW{uuid.uuid4().hex[:8]}")
        self.assertEqual(r.status_code, 201)
        self._verify(self.admin, r.get_json()["tip_id"], "approve")
        self.assertEqual(self._send(self.sender).status_code, 402)

    def test_tip_validation(self):
        r = self._tip(self.sender, 0.5, f"MIN{uuid.uuid4().hex[:8]}")
        self.assertEqual(r.status_code, 400)

        self._login(self.target)
        r = self.client.post("/api/tips/declare", json={
            "target_username": self.target.username, "amount": 5,
            "cashapp_ref": f"SELF{uuid.uuid4().hex[:8]}",
        })
        self.assertEqual(r.status_code, 400)

        from __init__ import db
        self.target.cash_app_tag = None
        db.session.commit()
        r = self._tip(self.sender, 5, f"NOTAG{uuid.uuid4().hex[:8]}")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "no_cashtag")
    def _open_thread(self, user):
        self._login(user)
        return self.client.post("/api/dm/threads", json={"username": self.target.username})

    def _message_thread(self, user, thread_id, content="hi"):
        self._login(user)
        return self.client.post(f"/api/dm/threads/{thread_id}/messages", json={"content": content})

    def test_pay_to_message_unlock_spent_per_message_not_per_thread(self):
        from __init__ import db
        from models import Tip
        self.target.who_can_message = "pay_to_message"
        db.session.commit()

        r = self._open_thread(self.sender)
        self.assertEqual(r.status_code, 402, r.get_json())
        self.assertEqual(r.get_json()["code"], "pay_required")

        r = self._declare(self.sender, f"PTM{uuid.uuid4().hex[:8]}")
        self._verify(self.admin, r.get_json()["unlock_id"], "approve")

        r = self._open_thread(self.sender)
        self.assertIn(r.status_code, (200, 201), r.get_json())
        thread_id = r.get_json()["thread_id"]
        unlock = Tip.query.filter_by(receiver_id=self.target.id, purpose="dm_unlock",
                                     status="verified").first()
        self.assertIsNone(unlock.consumed_at, "opening a thread must not spend the unlock")

        r = self._message_thread(self.sender, thread_id, "first")
        self.assertIn(r.status_code, (200, 201), r.get_json())
        db.session.refresh(unlock)
        self.assertIsNotNone(unlock.consumed_at)

        r = self._message_thread(self.sender, thread_id, "second")
        self.assertEqual(r.status_code, 402, r.get_json())

    def test_tip_and_unlock_endpoints_are_csrf_protected(self):
        csrf = self.app.extensions["csrf"]
        self.assertNotIn("dm_unlock", csrf._exempt_blueprints)

    def test_pay_to_message_ephemeral_send_requires_unlock(self):
        from __init__ import db
        from models import Tip
        self.target.who_can_message = "pay_to_message"
        db.session.commit()

        r = self._declare(self.sender, f"EPH{uuid.uuid4().hex[:8]}")
        self._verify(self.admin, r.get_json()["unlock_id"], "approve")
        thread_id = self._open_thread(self.sender).get_json()["thread_id"]

        self._login(self.sender)
        r = self.client.post("/api/dm/messages/send-ephemeral", json={
            "thread_id": thread_id, "content": "vanishing", "seconds": 30})
        self.assertEqual(r.status_code, 200, r.get_json())
        unlock = Tip.query.filter_by(receiver_id=self.target.id, purpose="dm_unlock",
                                     status="verified").first()
        db.session.refresh(unlock)
        self.assertIsNotNone(unlock.consumed_at)

        r = self.client.post("/api/dm/messages/send-ephemeral", json={
            "thread_id": thread_id, "content": "again", "seconds": 30})
        self.assertEqual(r.status_code, 402, r.get_json())


if __name__ == "__main__":
    unittest.main(verbosity=2)
