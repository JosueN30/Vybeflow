"""Age cutoff for what the feed shows. Older posts stay in the database."""
from datetime import UTC, datetime, timedelta

from flask import current_app

DEFAULT_FEED_MAX_AGE_DAYS = 30


def feed_cutoff():
    """Naive-UTC datetime before which posts are hidden from the feed, or None if disabled.

    Set FEED_MAX_AGE_DAYS to change the age; 0 (or less) turns the cutoff off.
    """
    try:
        days = int(current_app.config.get("FEED_MAX_AGE_DAYS", DEFAULT_FEED_MAX_AGE_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_FEED_MAX_AGE_DAYS
    if days <= 0:
        return None
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
