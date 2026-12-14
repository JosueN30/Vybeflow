"""
utils/auth.py — Canonical session-based authentication helpers for VybeFlow.

All modules should import from here instead of duplicating session lookups.
"""

from functools import wraps

from flask import flash, jsonify, redirect, session, url_for


def get_session_username() -> str:
    """Return the stripped session username, or '' if not logged in."""
    return (session.get("username") or "").strip()


def get_session_uid() -> int | None:
    """Return the session user_id integer, or None if not logged in."""
    uid = session.get("user_id")
    if uid is None:
        return None
    try:
        return int(uid)
    except (ValueError, TypeError):
        import logging as _log_mod
        _log_mod.getLogger("vybeflow.auth").warning(
            "Session user_id tampered or corrupt: %r — treating as unauthenticated", uid
        )
        return None


def get_session_user():
    """
    Look up the User ORM object for the current session.
    Cross-validates user_id AND username to prevent session grafting.
    Returns the User instance or None (no DB hit when not logged in).
    """
    username = get_session_username()
    if not username:
        return None
    uid = get_session_uid()
    from models import User
    user = User.query.filter_by(username=username).first()
    # Cross-validate: if a user_id is stored in the session it must match
    if user and uid is not None and user.id != uid:
        return None
    return user


def require_auth_json():
    """
    Decorator for API routes that require authentication.
    Returns 401 JSON on failure; passes `_user` keyword arg to the wrapped function.

    Usage:
        @bp.post("/api/something")
        @require_auth_json()
        def my_handler(_user, **kwargs):
            ...
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_session_user()
            if not user:
                return jsonify({"ok": False, "error": "Login required", "login_required": True}), 401
            return fn(*args, _user=user, **kwargs)
        return wrapper
    return decorator


def require_auth_page():
    """
    Decorator for page routes that require authentication.
    Redirects to /login on failure; passes `_user` keyword arg to the wrapped function.

    Usage:
        @app.get("/dashboard")
        @require_auth_page()
        def dashboard(_user, **kwargs):
            ...
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_session_user()
            if not user:
                flash("Please log in first.", "warning")
                return redirect(url_for("login"))
            return fn(*args, _user=user, **kwargs)
        return wrapper
    return decorator
