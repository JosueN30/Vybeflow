"""
tests/conftest.py — Shared test fixtures for VybeFlow test suite
=================================================================
Ensures all tests use an in-memory SQLite database so the production
database (instance/vybeflow.db) is never touched.
"""
from __future__ import annotations

import os
import sys

import pytest

# Project root on path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("WEBAUTHN_RP_ID", "localhost")
os.environ.setdefault("WEBAUTHN_ORIGIN", "http://localhost:5000")
os.environ.setdefault("DST_ENFORCEMENT", "advisory")
os.environ.setdefault("SESSION_COOKIE_SECURE", "false")


@pytest.fixture(scope="session")
def _shared_app():
    """Lazily create one app for the entire test session to avoid import overhead."""
    from app import create_app
    a, _ = create_app(test_config={
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SERVER_NAME": None,
    })
    from __init__ import db
    with a.app_context():
        db.create_all()
    return a
