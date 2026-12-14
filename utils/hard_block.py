"""
utils/hard_block.py — VybeFlow Hard Block System
==================================================

Provides:
  @check_block_status      — route decorator: redirects blocked visitors to
                             the broken-screen page before any profile data loads
  apply_hard_block_penalty — subtracts 10 trust_score points from the blocked
                             user (called at block-creation time, NOT view time)
  HARD_BLOCK_SCORE_PENALTY — int constant (10) exported for tests / admin UI

Integration points:
  • app.py   /profile/<username>     → decorated with @check_block_status
  • app.py   POST /api/block/user    → calls apply_hard_block_penalty on permanent blocks
  • inbox_shield.py Strike 3         → adds blocked_view_url to JSON response
"""

from __future__ import annotations

import logging
from functools import wraps

_log = logging.getLogger("vybeflow.hard_block")

HARD_BLOCK_SCORE_PENALTY = 10  # points subtracted from the BLOCKED user's trust_score


# ─────────────────────────────────────────────────────────────────────────────
# Penalty helper (called at block-creation time)
# ─────────────────────────────────────────────────────────────────────────────

def apply_hard_block_penalty(blocked_user_id: int) -> int:
    """
    Subtract HARD_BLOCK_SCORE_PENALTY from the blocked user's trust_score.
    Clamps the score at 0 (never goes negative).
    Returns the new trust_score value.

    Safe to call multiple times — the block endpoint should call this only
    once per permanent block creation.
    """
    try:
        from __init__ import db
        from models import User
        user = db.session.get(User, blocked_user_id)
        if user is None:
            return 0
        current = int(getattr(user, "trust_score", 50) or 50)
        new_score = max(0, current - HARD_BLOCK_SCORE_PENALTY)
        user.trust_score = new_score
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        _log.info("hard_block: trust_score %d → %d for user_id=%d",
                  current, new_score, blocked_user_id)
        return new_score
    except Exception as exc:
        _log.error("apply_hard_block_penalty error: %s", exc)
        try:
            from __init__ import db
            db.session.rollback()
        except Exception:  # noqa: S110
            pass
        return -1


# ─────────────────────────────────────────────────────────────────────────────
# Route decorator
# ─────────────────────────────────────────────────────────────────────────────

def check_block_status(f):
    """
    Flask route decorator for any endpoint that accepts a `username` path
    parameter representing the profile being viewed.

    If the profile owner (username) has an active Hard Block on the current
    logged-in viewer, the visitor is silently redirected to the broken-screen
    blocked_view page BEFORE any profile data is loaded.

    Unauthenticated visitors are let through (they'll hit the normal 404 flow).
    Own-profile views are always allowed.

    Usage:
        @app.get("/profile/<username>")
        @check_block_status
        def user_profile(username):
            ...
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        target_username = kwargs.get("username", "")
        if not target_username:
            return f(*args, **kwargs)

        from flask import redirect, session, url_for
        viewer_username = (session.get("username") or "").strip()
        if not viewer_username:
            # Unauthenticated — fall through to the route's own handling
            return f(*args, **kwargs)

        try:
            from sqlalchemy import func

            from models import Block, User

            target = User.query.filter(
                func.lower(User.username) == target_username.lower()
            ).first()
            viewer = User.query.filter(
                func.lower(User.username) == viewer_username.lower()
            ).first()

            if target and viewer and target.id != viewer.id:  # noqa: SIM102
                # Profile owner blocked the viewer → broken screen
                if Block.is_blocked(target.id, viewer.id):
                    _log.info(
                        "hard_block redirect: user_id=%d tried to view blocked profile of user_id=%d",
                        viewer.id, target.id,
                    )
                    return redirect(
                        url_for("hard_blocked_view", username=target_username)
                    )
        except Exception as exc:
            _log.warning("check_block_status error (failing open): %s", exc)

        return f(*args, **kwargs)

    return decorated
