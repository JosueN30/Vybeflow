"""
VybeFlow — shared SQLAlchemy + Migrate instances.

The real application factory is in app.py (create_app).
All blueprints and routes import `db` from here to avoid circular imports.
"""

import sqlite3

from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.engine import Engine

db = SQLAlchemy()
migrate = Migrate()


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    """Enable FK enforcement for every SQLite connection.
    Without this, SQLite silently ignores ON DELETE CASCADE / RESTRICT rules.
    Has no effect on non-SQLite engines.
    """
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
