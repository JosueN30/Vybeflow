"""
Throwback Mode — Blueprint
==========================
Turns on the 2011 look and opens /throwback: your old posts, on-this-day
memories, old-school tracks and classic internet culture.
"""

from datetime import UTC, datetime

from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for

from __init__ import db
from models import Post, User

throwback_bp = Blueprint("throwback", __name__, url_prefix="/throwback")

# Titles and artists only. Listening happens on YouTube, so no audio is hosted here.
OLD_SCHOOL_TRACKS = [
    ("Teenage Dirtbag", "Wheatus", 2000),
    ("Hey Ya!", "OutKast", 2003),
    ("Mr. Brightside", "The Killers", 2003),
    ("Crazy in Love", "Beyonce", 2003),
    ("Gold Digger", "Kanye West", 2005),
    ("Bleeding Love", "Leona Lewis", 2007),
    ("Umbrella", "Rihanna", 2007),
    ("Single Ladies", "Beyonce", 2008),
    ("Lollipop", "Lil Wayne", 2008),
    ("Boom Boom Pow", "The Black Eyed Peas", 2009),
    ("Party in the U.S.A.", "Miley Cyrus", 2009),
]

INTERNET_CULTURE = [
    ("AIM", "Away messages, buddy icons and that door slam when someone signed on."),
    ("GeoCities", "Free homepages with tiled backgrounds, under-construction GIFs and visitor counters."),
    ("MySpace", "The Top 8, custom HTML profiles and a song that autoplayed when you visited."),
    ("Winamp", "Skinnable media player with the llama and a visualizer that never got old."),
    ("Xanga and LiveJournal", "Long diary posts, mood icons and a comment section that felt like a friend group."),
    ("Neopets and Club Penguin", "Virtual pets, virtual igloos and far too much time spent saving up for items."),
    ("Newgrounds", "Flash games and animations that spread through forum links and email chains."),
]


def _current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return db.session.get(User, int(uid))


def _post_json(post):
    return {
        "id": post.id,
        "caption": post.caption or "",
        "media_url": post.media_url or "",
        "media_type": post.media_type or "",
        "created_at": post.created_at.strftime("%b %d, %Y") if post.created_at else "",
        "years_ago": (datetime.now(UTC).year - post.created_at.year) if post.created_at else 0,
    }


@throwback_bp.get("/")
def page():
    user = _current_user()
    if not user:
        return redirect(url_for("login"))

    posts = (
        Post.query.filter_by(author_id=user.id)
        .order_by(Post.created_at.asc())
        .limit(500)
        .all()
    )
    today = datetime.now(UTC)
    on_this_day = [
        _post_json(p) for p in posts
        if p.created_at and p.created_at.month == today.month
        and p.created_at.day == today.day and p.created_at.year < today.year
    ]
    oldest = [_post_json(p) for p in posts[:12]]
    tracks = [{
        "title": t, "artist": a, "year": y,
        "search_url": f"https://www.youtube.com/results?search_query={(t + ' ' + a).replace(' ', '+')}",
    } for t, a, y in OLD_SCHOOL_TRACKS]
    return render_template(
        "throwback.html",
        user=user,
        on_this_day=on_this_day,
        oldest=oldest,
        tracks=tracks,
        culture=INTERNET_CULTURE,
    )


@throwback_bp.post("/api/toggle")
def toggle():
    user = _current_user()
    if not user:
        return jsonify({"ok": False, "error": "Log in first"}), 401
    payload = request.get_json(silent=True) or {}
    if "enabled" in payload:
        user.throwback_mode = bool(payload["enabled"])
    else:
        user.throwback_mode = not bool(user.throwback_mode)
    db.session.commit()
    return jsonify({"ok": True, "enabled": bool(user.throwback_mode)})
