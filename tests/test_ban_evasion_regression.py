import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from __init__ import db
from app import create_app
from models import DeviceFingerprint, DeviceFingerprintBan, IdentityHashBlacklist, User, UserVerification


class TestBanEvasionRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, _ = create_app("testing", test_config={
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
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
        db.session.execute(db.delete(DeviceFingerprintBan))
        db.session.execute(db.delete(IdentityHashBlacklist))
        db.session.execute(db.delete(UserVerification))
        db.session.execute(db.delete(DeviceFingerprint))
        db.session.execute(db.delete(User))
        db.session.commit()

    def test_ban_helper_blacklists_email_phone_and_device(self):
        from app import _ban_user_and_blacklist

        user = User(username="ban_evasion_user", email="banned@example.com", password_hash="x")
        db.session.add(user)
        db.session.flush()

        db.session.add(DeviceFingerprint(user_id=user.id, fingerprint_hash="fp-123"))
        db.session.add(UserVerification(user_id=user.id, phone_number="+15550009999", phone_verified=True))
        db.session.commit()

        _ban_user_and_blacklist(user, "test ban", "ban-evasion-regression")

        self.assertTrue(user.is_banned)
        self.assertTrue(IdentityHashBlacklist.is_blocked("email", "banned@example.com"))
        self.assertTrue(IdentityHashBlacklist.is_blocked("phone", "+15550009999"))
        self.assertTrue(DeviceFingerprintBan.is_banned("fp-123"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
