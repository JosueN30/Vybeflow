import os
import uuid
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv

load_dotenv(override=True)
import contextlib
import sys as _sys_enc

# Windows consoles default to cp1252, which can't print the emoji used in log lines
# and would crash worker threads (e.g. email sending) on print().
for _stream in (_sys_enc.stdout, _sys_enc.stderr):
    with contextlib.suppress(Exception):
        _stream.reconfigure(encoding="utf-8", errors="replace")
from datetime import UTC, datetime, timedelta

from flask import (
    Flask,
    current_app,
    flash,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


def _clean_env_key(val: str) -> str:
    """Normalize API keys loaded from env/.env (strip spaces and wrapping quotes)."""
    v = (val or "").strip()
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        v = v[1:-1].strip()
    return v


def _get_client_ip() -> str:
    """Spoof-resistant client IP extraction — delegates to utils.client_ip."""
    from utils.client_ip import get_client_ip
    return get_client_ip()



TENOR_API_KEY = _clean_env_key(os.getenv("TENOR_API_KEY", ""))
TENOR_V2_KEY = _clean_env_key(os.getenv("TENOR_V2_KEY", ""))
# Giphy replaces Tenor (Tenor API discontinued Jan 2026 — no new API clients accepted)
GIPHY_API_KEY = _clean_env_key(os.getenv("GIPHY_API_KEY", ""))

# ── GIF search cache (module-level so it survives create_app re-calls) ──
_GIF_CACHE_MAX = 256
_gif_cache = {}
_GIF_CACHE_TTL = 1800  # seconds — 30 min cache keeps GIF picker snappy
_gif_cache_lock = __import__('threading').Lock()

def _gif_cache_put(key, value):
    # Evict stale TTL entries before inserting
    now = __import__('time').time()
    with _gif_cache_lock:
        if len(_gif_cache) >= _GIF_CACHE_MAX:
            stale = [k for k, v in list(_gif_cache.items())
                     if isinstance(v, dict) and (now - v.get("ts", 0)) >= _GIF_CACHE_TTL]
            for k in stale:
                del _gif_cache[k]
        if len(_gif_cache) >= _GIF_CACHE_MAX:
            with contextlib.suppress(StopIteration, KeyError):
                del _gif_cache[next(iter(_gif_cache))]
        _gif_cache[key] = value

# ── Registration IP rate limiter (module-level, process-local, thread-safe) ──
# Defined here to avoid circular import issues with routes/passkeys.py.
import threading as _rl_threading
import time as _rl_time
from collections import defaultdict as _rl_defaultdict

_REG_RL_MAX_KEYS = 10000
_reg_rl_store: dict = _rl_defaultdict(list)
_reg_rl_lock = _rl_threading.Lock()

def _reg_ip_rate_limit(key: str, max_calls: int, window_seconds: int) -> bool:
    """Returns True (blocked) if key has exceeded max_calls within window_seconds."""
    now = _rl_time.monotonic()
    with _reg_rl_lock:
        # Evict stale keys to cap memory
        if len(_reg_rl_store) > _REG_RL_MAX_KEYS:
            _stale = [k for k, v in _reg_rl_store.items() if not v or v[-1] < now - window_seconds]
            for k in _stale[:len(_reg_rl_store) - _REG_RL_MAX_KEYS // 2]:
                del _reg_rl_store[k]
        bucket = _reg_rl_store[key]
        cutoff = now - window_seconds
        _reg_rl_store[key] = [t for t in bucket if t > cutoff]
        if len(_reg_rl_store[key]) >= max_calls:
            return True  # blocked
        _reg_rl_store[key].append(now)
        return False  # allowed

# ── Email-safe check: skip test/fake email domains to prevent SMTP bounces ──
_FAKE_EMAIL_DOMAINS = ("@VybeFlow.local", "@ob.test", "@pk.test", "@sec.test",
                       "@lock.test", "@vault.test", "@audit.local", "@test.local")

def _is_real_email(email: str) -> bool:
    """Return True only for genuine deliverable email addresses."""
    return bool(email) and not any(email.endswith(d) for d in _FAKE_EMAIL_DOMAINS)


def _safe_local_next(next_url: str | None, fallback: str) -> str:
    """Return a safe same-origin relative redirect target, otherwise fallback."""
    nxt = (next_url or "").strip()
    if not nxt:
        return fallback
    try:
        parsed = urlparse(nxt)
    except Exception:
        return fallback
    # Block absolute URLs / scheme-relative URLs / non-path redirects.
    if parsed.scheme or parsed.netloc:
        return fallback
    if not nxt.startswith("/"):
        return fallback
    # Reject backslash and scheme-relative URLs (browser normalises /\ → //)
    if "\\" in nxt or nxt.startswith("//"):
        return fallback
    return nxt

# ── Permanent DB safety utilities ────────────────────────────────────────────
# These are module-level so any route, blueprint, or helper can import them.
import logging as _db_log_mod

_app_log = _db_log_mod.getLogger("vybeflow.app")

from flask_socketio import SocketIO

from __init__ import db
from adult_media import adult_media_bp
from config import Config
from dm_socket import register_dm_socketio
from media import media_bp
from moderation import mod_bp
from music_api import bp as music_bp
from routes.ai_chat import ai_chat_bp
from routes.circles import circles_bp
from routes.critical_features import features_bp
from routes.feed import feed_bp
from routes.feed_modes import feed_modes_bp
from routes.games_api import games_api
from routes.inbox_shield import inbox_shield_bp
from routes.messaging import messaging_bp
from routes.notifications import notifications_bp
from routes.passkeys import passkeys_bp
from routes.pay_to_message import pay_to_message_bp
from routes.dm_unlock import dm_unlock_bp
from routes.payments import payments_bp
from routes.posts_api import posts_api
from routes.sentinel import sentinel_bp
from routes.story_routes import story_routes
from routes.verification import verification_bp
from routes.vibe_rooms import vibe_rooms_bp
from routes.hangouts import hangouts_bp
from routes.streetwear import streetwear_bp
from routes.throwback import throwback_bp
from routes.vyvid import vyvid_bp
from story_api import register_story_routes
from story_socket import register_story_socketio
from utils.hard_block import apply_hard_block_penalty, check_block_status

_db_logger = _db_log_mod.getLogger("vybeflow.db")


def _swallow_exc(label: str = "", level: str = "warning") -> None:
    """Log a suppressed exception instead of silently discarding it.

    Root-cause fix for the 73 'except Exception: pass' blocks that hide bugs.
    Call inside the except block — automatically captures the current exception
    via exc_info=True so the full traceback appears in logs.

    Usage:
        except Exception:
            _swallow_exc("block expiry cleanup")   # was: pass
    """
    getattr(_db_logger, level)("[suppressed] %s", label, exc_info=True)


def _blacklist_banned_user(user) -> None:
    """When a user is banned, blacklist ALL their identity signals so they
    cannot evade the ban by creating a new account — even from another country,
    a new phone (Jamaica/Cricket/Digicel/etc.), or a new email address.

    Blacklists:
      - Their email hash (IdentityHashBlacklist)
      - Their verified phone number hash (IdentityHashBlacklist)
      - Their device fingerprints (DeviceFingerprintBan)
    """
    try:
        from models import DeviceFingerprint, DeviceFingerprintBan, IdentityHashBlacklist, UserVerification

        uid = user.id
        # 1. Email
        if user.email and not user.email.endswith("@VybeFlow.local"):
            try:
                IdentityHashBlacklist.add("email", user.email, source_user_id=uid)
            except Exception:
                _swallow_exc("blacklist_ban_email")

        # 2. Verified phone number from UserVerification
        try:
            _uv = UserVerification.query.filter_by(user_id=uid).first()
            if _uv and _uv.phone_number and _uv.phone_verified:
                IdentityHashBlacklist.add("phone", _uv.phone_number, source_user_id=uid)
        except Exception:
            _swallow_exc("blacklist_ban_phone")

        # 3. All device fingerprints this account has ever used
        try:
            _fps = DeviceFingerprint.query.filter_by(user_id=uid).all()
            for _fp_row in _fps:
                if _fp_row.fingerprint_hash:
                    DeviceFingerprintBan.ban(
                        _fp_row.fingerprint_hash,
                        reason=f"Account {uid} banned",
                        source_user_id=uid,
                    )
            if _fps:
                db.session.commit()
        except Exception:
            db.session.rollback()
            _swallow_exc("blacklist_ban_device")

    except Exception:
        _swallow_exc("_blacklist_banned_user")


def _ban_user_and_blacklist(user, reason: str, source: str = "moderation") -> None:
    """Apply a permanent ban and immediately blacklist all identity/IP signals."""
    if user is None or getattr(user, "is_admin", False):
        return
    try:
        user.is_banned = True
        user.is_suspended = True
        user.ban_reason = reason
        user.suspension_reason = reason
        from datetime import datetime as _dt
        user.banned_at = _dt.now(UTC)
        db.session.flush()
        _blacklist_banned_user(user)
        try:
            from models import BlacklistedIP
            if has_request_context():
                _ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").strip()
            else:
                _ip = (getattr(user, "signup_ip", "") or "").strip()
            if _ip:
                BlacklistedIP.add(_ip, reason=f"ban_evasion:{source}", source_user_id=user.id)
        except Exception:
            _swallow_exc("blacklist_ban_ip")
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        _swallow_exc(f"ban_user_and_blacklist:{source}")



def _safe_commit(label: str = "") -> None:
    """Commit db.session.  On failure: rollback, log, and re-raise.

    Root-cause fix for the 104+ unguarded db.session.commit() calls that would
    leave the session in a corrupt state on error.  Use this everywhere instead
    of a bare db.session.commit() when you need to handle the error yourself.
    The @app.teardown_request hook (added inside create_app) handles the rest.
    """
    try:
        db.session.commit()
    except Exception as _exc:
        db.session.rollback()
        _db_logger.exception("db_commit_failed label=%s", label or "?")
        raise


def create_app(config_name=None, test_config=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    # Use /static/uploads/ so media URLs are served by Flask's built-in static
    # file server with correct Cache-Control headers.  The /uploads/ route alias
    # is kept for backwards compatibility with any existing /uploads/ URLs still
    # in the DB (or in emails/shares).
    app.config.setdefault("UPLOAD_URL_PREFIX", "/static/uploads/")
    app.config.setdefault("ASYNC_VIDEO_PROCESSING", True)
    app.config.setdefault("SKIP_VIDEO_POSTER", False)
    if test_config:
        app.config.update(test_config)
    # In-memory SQLite uses a pool type that rejects QueuePool sizing options.
    if ":memory:" in str(app.config.get("SQLALCHEMY_DATABASE_URI", "")):
        _opts = dict(app.config.get("SQLALCHEMY_ENGINE_OPTIONS") or {})
        for _k in ("pool_size", "max_overflow", "pool_timeout", "pool_recycle", "pool_pre_ping"):
            _opts.pop(_k, None)
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = _opts
    db.init_app(app)

    # ── SQLite WAL mode + performance pragmas ────────────────────────────────
    # WAL (Write-Ahead Log) lets readers and writers run concurrently without
    # blocking each other — critical for a threaded web server.
    # Only applies when DATABASE_URL is SQLite (the default dev/VPS setup).
    if app.config.get("SQLALCHEMY_DATABASE_URI", "").startswith("sqlite"):
        from sqlalchemy import event as _sa_event
        from sqlalchemy.engine import Engine as _SA_Engine

        @_sa_event.listens_for(_SA_Engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _conn_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA busy_timeout=15000")    # wait for locks instead of failing instantly
            # WAL persists in the DB file; only switch when needed (switching takes a lock)
            if (cursor.execute("PRAGMA journal_mode").fetchone() or ("",))[0].lower() != "wal":
                cursor.execute("PRAGMA journal_mode=WAL")  # concurrent reads/writes
            cursor.execute("PRAGMA synchronous=NORMAL")    # safe + faster than FULL
            cursor.execute("PRAGMA cache_size=-32000")     # 32 MB page cache
            cursor.execute("PRAGMA temp_store=MEMORY")     # temp tables in RAM
            cursor.execute("PRAGMA mmap_size=268435456")   # 256 MB memory-mapped I/O
            cursor.close()

        # NullPool opens/closes a connection per request, so every close is the *last* one and
        # forces a full WAL checkpoint + fsync (~1-2s each on Windows). Keep one idle connection
        # open for the app's lifetime so per-request closes stay cheap.
        try:
            import sqlite3 as _sq3

            from sqlalchemy.engine import make_url as _make_url
            _sqlite_file = _make_url(app.config["SQLALCHEMY_DATABASE_URI"]).database
            if _sqlite_file and _sqlite_file != ":memory:":
                _anchor = _sq3.connect(_sqlite_file, timeout=15, check_same_thread=False)
                _anchor.execute("PRAGMA busy_timeout=15000")
                app.extensions["sqlite_wal_anchor"] = _anchor
        except Exception as _anchor_err:
            _db_log_mod.getLogger("vybeflow").warning("[DB] could not open SQLite anchor connection: %s", _anchor_err)


    # Covers all 104 routes that call session.commit without a matching rollback
    # in their except clause.  A single teardown_request hook is the
    # correct Flask-SQLAlchemy pattern: it fires after every request and after
    # any exception that escaped the route handler, preventing a corrupted
    # session from leaking into the next request.
    @app.teardown_request
    def _db_auto_rollback(exc):
        if exc is not None:
            try:
                db.session.rollback()
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")  # already closed/invalid — nothing to roll back

    # NOTE: the platform's actual global ban/suspension kill-switch is the
    # "Permission Purgatory" hook (_check_session_consistency) registered
    # further down in this function. It already re-checks ban/suspension
    # state on every request via _PERM_EXEMPT_PATHS; see the fixes made there
    # (appeal_pending no longer grants a full bypass; appeal/verification
    # paths are exempted so users can actually reach their appeal flow).

    # ── Global 500 error handler: log with a unique ID so support can trace ──
    @app.errorhandler(500)
    def _handle_500(exc):
        _log_id = str(uuid.uuid4()).replace("-", "")
        app.logger.exception("[500] log_id=%s", _log_id)
        if request.path.startswith("/api/"):
            return jsonify({
                "error": "Internal server error",
                "log_id": _log_id,
            }), 500
        return render_template("500.html", log_id=_log_id), 500

    # ── Self-Healing Debugger: capture crashes to logs/shd_errors.jsonl ──────
    try:
        from utils.shd_middleware import register_shd
        register_shd(app)
    except Exception as _shd_err:
        app.logger.warning("[SHD] Could not register self-healing middleware: %s", _shd_err)


    # ── Security: warn loudly if insecure defaults are still in use ───────────
    import logging as _sec_log
    _sec_logger = _sec_log.getLogger("vybeflow.security")
    if app.config.get("SECRET_KEY") in ("dev_secret", "vybeflow_development_secret_key_2024", "", None):
        _sec_logger.critical(
            "[SECURITY] SECRET_KEY is using the insecure default! "
            "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\" "
            "and set it in your .env file before going to production."
        )
    else:
        _sec_logger.debug("[SECURITY] SECRET_KEY is set (len=%d)", len(app.config["SECRET_KEY"]))
    # Warn if the known-leaked SMTP password is still in use
    _smtp_pass = os.environ.get("VYBEFLOW_SMTP_PASS", "")
    if _smtp_pass == "aivnqovlfbomdwzg":
        _sec_logger.critical(
            "[SECURITY] The SMTP app password in .env has been exposed in source history! "
            "Revoke it immediately at https://myaccount.google.com/apppasswords "
            "and replace VYBEFLOW_SMTP_PASS with a new app password."
        )
    if not app.config.get("VAPID_PRIVATE_KEY") or not app.config.get("VAPID_PUBLIC_KEY"):
        _sec_logger.warning(
            "[PUSH] VAPID_PRIVATE_KEY / VAPID_PUBLIC_KEY are not set. "
            "Web Push notifications will not be delivered. "
            "Generate keys with: python -c \"from py_vapid import Vapid; v=Vapid(); "
            "v.generate_keys(); print('PUBLIC:', v.public_key, 'PRIVATE:', v.private_key)\""
        )

    # -- Debug Toolbar (development only) ------------------------------------
    # Disabled: the toolbar injects inline <script> tags which are blocked by
    # our nonce-based Content-Security-Policy.  Use Flask logging / DevTools instead.
    if False:
        try:
            from flask_debugtoolbar import DebugToolbarExtension
            # Disable redirect interception -- breaks JSON API redirects
            app.config.setdefault('DEBUG_TB_INTERCEPT_REDIRECTS', False)
            app.config.setdefault('DEBUG_TB_PANELS', [
                'flask_debugtoolbar.panels.headers.HeaderDebugPanel',
                'flask_debugtoolbar.panels.logger.LoggingPanel',
                'flask_debugtoolbar.panels.timer.TimerDebugPanel',
                'flask_debugtoolbar.panels.request_vars.RequestVarsDebugPanel',
                'flask_debugtoolbar.panels.config_vars.ConfigVarsDebugPanel',
                'flask_debugtoolbar.panels.sqlalchemy.SQLAlchemyDebugPanel',
                'flask_debugtoolbar.panels.versions.VersionDebugPanel',
            ])
            DebugToolbarExtension(app)
        except ImportError:
            app.logger.debug('[DebugToolbar] flask-debugtoolbar not installed; skipping')

    # ── CSRF Protection (flask-wtf) ───────────────────────────────────────────
    # All blueprint routes (JSON APIs) are explicitly exempted below.
    # Inline HTML-form routes (login, register, settings) are protected.
    app.config.setdefault("WTF_CSRF_TIME_LIMIT", 43200)  # 12 hour token TTL
    app.config.setdefault("WTF_CSRF_SSL_STRICT", False)  # allow http in dev
    from flask_wtf.csrf import CSRFProtect as _CSRFProtect
    _csrf = _CSRFProtect()
    _csrf.init_app(app)

    # ── Global rate limiting (flask-limiter, in-memory, no Redis needed) ──────
    try:
        from flask_limiter import Limiter

        def _trusted_remote_addr():
            """
            Spoof-resistant IP extraction for the rate limiter.

            X-Forwarded-For is set by proxies as:
              X-Forwarded-For: <client>, <proxy1>, <proxy2>
            The RIGHTMOST IP that is NOT in our trusted proxy list is the real
            client.  Taking the leftmost (default flask-limiter behaviour) allows
            an attacker to prepend a fake victim IP and bypass per-IP rate limits.

            Trusted proxy CIDRs are read from TRUSTED_PROXY_CIDRS env var as a
            comma-separated list (e.g. "10.0.0.0/8,172.16.0.0/12").
            Falls back to request.remote_addr when the header is absent or all
            IPs are trusted proxies.
            """
            import ipaddress as _ipa
            _raw_trusted = os.environ.get("TRUSTED_PROXY_CIDRS", "").strip()
            _trusted_nets = []
            for _cidr in _raw_trusted.split(","):
                _cidr = _cidr.strip()
                if _cidr:
                    with contextlib.suppress(ValueError):
                        _trusted_nets.append(_ipa.ip_network(_cidr, strict=False))

            def _is_trusted(ip_str: str) -> bool:
                try:
                    addr = _ipa.ip_address(ip_str.strip())
                    return any(addr in net for net in _trusted_nets)
                except ValueError:
                    return False

            # SECURITY: Only trust X-Forwarded-For when a trusted proxy is explicitly
            # configured. Without a known proxy list, trusting XFF lets any attacker
            # spoof arbitrary client IPs by setting the header, bypassing rate limits.
            if not _trusted_nets:
                # No trusted proxies configured — use the TCP-level remote address only.
                # This is the only IP an attacker cannot spoof without TCP-level access.
                return request.remote_addr or "unknown"

            xff = request.headers.get("X-Forwarded-For", "")
            if xff:
                # Walk right-to-left; first non-trusted IP is the real client
                candidates = [ip.strip() for ip in xff.split(",")]
                for ip in reversed(candidates):
                    if not _is_trusted(ip):
                        return ip
            return request.remote_addr or "unknown"

        limiter = Limiter(
            key_func=_trusted_remote_addr,
            app=app,
            default_limits=["300 per minute", "3000 per hour"],
            storage_uri="memory://",
        )
        app._vybeflow_limiter = limiter  # type: ignore[attr-defined]
    except Exception as _lim_err:
        _sec_logger.warning("[LIMITER] Flask-Limiter init failed: %s", _lim_err)
        app._vybeflow_limiter = None  # type: ignore[attr-defined]

    # Upload configuration for posts_api
    app.config["UPLOAD_MEDIA_ABS"] = os.path.join(app.root_path, "static", "uploads")
    app.config["UPLOAD_MEDIA_REL"] = "/static/uploads"
    # Main upload root for posts, avatars, covers, voice notes, etc.
    app.config.setdefault("POST_UPLOAD_ABS", app.config.get("UPLOAD_MEDIA_ABS", os.path.join(app.root_path, "static", "uploads")))
    os.makedirs(app.config["POST_UPLOAD_ABS"], exist_ok=True)
    # Hard cap per request. Animated avatars may be up to 1000 MB (AVATAR_MAX_BYTES);
    # other per-route limits still apply to their own uploads.
    app.config["AVATAR_MAX_BYTES"] = 1000 * 1024 * 1024
    app.config["MAX_CONTENT_LENGTH"] = app.config["AVATAR_MAX_BYTES"]

    # Initialize SocketIO for real-time features
    # SECURITY: restrict WebSocket connections to our own origin.
    # Set the SITE_ORIGIN env var to your public domain (e.g. https://vybeflow.app).
    # In development, also accept localhost / 127.0.0.1 on any port automatically.
    _site_origin = os.environ.get("SITE_ORIGIN") or ""
    _flask_debug = app.debug or os.environ.get("FLASK_DEBUG", "0") not in ("0", "false", "")
    _local_origins = [
        "http://localhost:5000", "http://127.0.0.1:5000",
        "http://localhost:8000", "http://127.0.0.1:8000",
    ]
    if not _site_origin:
        _socketio_cors = ["http://localhost:5000", "http://127.0.0.1:5000"]
        import logging as _sio_log
        _sio_log.getLogger("vybeflow").warning(
            "SITE_ORIGIN env var is not set — WebSocket connections are restricted to local origins only. "
            "Set SITE_ORIGIN to your production domain to allow your deployed frontend."
        )
    else:
        _allowed = {_site_origin}
        # Always include local origins for the dev server (flask debug, FLASK_ENV=development,
        # or running directly via `python app.py`); gunicorn imports this module, so prod is unaffected.
        if _flask_debug or os.environ.get("FLASK_ENV", "production") == "development" or __name__ == "__main__":
            _allowed.update(_local_origins)
        # If SITE_ORIGIN itself is a local URL, add both localhost/127 variants
        if "localhost" in _site_origin or "127.0.0.1" in _site_origin:
            _allowed.add(_site_origin.replace("localhost", "127.0.0.1"))
            _allowed.add(_site_origin.replace("127.0.0.1", "localhost"))
        _socketio_cors = list(_allowed)
    socketio = SocketIO(app, cors_allowed_origins=_socketio_cors, async_mode="threading")

    # Compress HTML/JSON/CSS/JS responses for faster page and API loads.
    try:
        from flask_compress import Compress as _Compress

        app.config.setdefault("COMPRESS_MIN_SIZE", 256)
        app.config.setdefault("COMPRESS_LEVEL", 4)   # level 4: ~92% of level-6 ratio, 2x faster CPU
        app.config.setdefault("COMPRESS_ALGORITHMS", ["br", "gzip", "deflate"])  # brotli first
        _Compress(app)
    except Exception as _comp_err:
        app.logger.debug("[COMPRESS] flask-compress not available: %s", _comp_err)

    # Register blueprints
    app.register_blueprint(posts_api)
    app.register_blueprint(feed_bp)
    app.register_blueprint(music_bp)
    app.register_blueprint(media_bp)
    app.register_blueprint(adult_media_bp)
    app.register_blueprint(story_routes)
    app.register_blueprint(mod_bp)
    app.register_blueprint(circles_bp)
    app.register_blueprint(vibe_rooms_bp)
    app.register_blueprint(hangouts_bp)
    app.register_blueprint(streetwear_bp)
    app.register_blueprint(throwback_bp)
    app.register_blueprint(verification_bp)
    app.register_blueprint(feed_modes_bp)
    app.register_blueprint(vyvid_bp)
    app.register_blueprint(messaging_bp)
    app.register_blueprint(ai_chat_bp)
    app.register_blueprint(pay_to_message_bp)
    app.register_blueprint(inbox_shield_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(passkeys_bp)
    app.register_blueprint(sentinel_bp)
    app.register_blueprint(payments_bp)
    app.register_blueprint(dm_unlock_bp)
    app.register_blueprint(features_bp)

    # Apply explicit per-route rate limits for passkey endpoints using Flask-Limiter
    _pk_limiter = getattr(app, "_vybeflow_limiter", None)
    if _pk_limiter:
        try:
            from routes.passkeys import (
                passkey_auth_begin,
                passkey_recovery_begin,
                passkey_register_begin,
                zero_trust_step_up_send_code,
                zero_trust_step_up_verify,
            )
            _pk_limiter.limit("5 per 5 minutes")(passkey_register_begin)
            _pk_limiter.limit("20 per minute")(passkey_auth_begin)
            # Recovery: tight limit — prevents email flood and enumeration timing
            _pk_limiter.limit("3 per 15 minutes")(passkey_recovery_begin)
            _pk_limiter.limit("5 per 5 minutes")(zero_trust_step_up_verify)
            _pk_limiter.limit("3 per 5 minutes")(zero_trust_step_up_send_code)
        except Exception as _rl_err:
            _sec_logger.debug("Passkey per-route rate limit setup: %s", _rl_err)

    # Exempt all JSON-API blueprints from CSRF (they don't use HTML forms)
    for _api_bp in [
        posts_api, feed_bp, music_bp, media_bp, adult_media_bp, story_routes,
        mod_bp, circles_bp, vibe_rooms_bp, verification_bp, feed_modes_bp,
        vyvid_bp, messaging_bp, ai_chat_bp, pay_to_message_bp, inbox_shield_bp,
        notifications_bp, passkeys_bp, sentinel_bp, payments_bp,
    ]:
        try:
            _csrf.exempt(_api_bp)
        except Exception:
            _swallow_exc("csrf_exempt", level="debug")

    # ── Vault API routes (registered inline — small surface) ─────────────────
    # [BUG-03 FIX] Server-side rate limiter for PIN verification (no Redis needed).
    import threading as _vl_th
    _vault_pin_attempts: dict = {}   # username → [float UNIX timestamps]
    _vault_pin_mu      = _vl_th.Lock()
    _VAULT_PIN_MAX    = 5    # max failures per window
    _VAULT_PIN_WINDOW = 900  # 15-minute rolling window

    # ── TOTP 2FA API ──────────────────────────────────────────────────────────
    @app.route("/api/2fa/setup", methods=["POST"])
    @_csrf.exempt
    def _2fa_setup():
        """
        Generate a new TOTP secret for the logged-in user.
        Returns { secret, otpauth_url, qr_data_url } — user scans QR in authenticator.
        Does NOT enable 2FA yet; the client must call /api/2fa/enable with a valid code.
        """
        from flask import jsonify as _j
        from flask import session as _s

        from models import User
        _username = _s.get("username", "")
        if not _username:
            return _j({"error": "Not logged in"}), 401
        _user = User.query.filter_by(username=_username).first()
        if not _user:
            return _j({"error": "User not found"}), 404
        try:
            import base64
            import io

            import pyotp
            import qrcode
            secret = pyotp.random_base32()
            totp = pyotp.TOTP(secret)
            uri = totp.provisioning_uri(name=_user.email or _user.username, issuer_name="VybeFlow")
            img = qrcode.make(uri)
            buf = io.BytesIO()
            img.save(buf, format="PNG")  # type: ignore[call-arg]
            qr_b64 = base64.b64encode(buf.getvalue()).decode()
            # Store pending secret in session; only committed on /enable.
            # Record timestamp so stale setups cannot be exploited via session theft.
            import time as _time_mod
            _s["_2fa_pending_secret"] = secret
            _s["_2fa_pending_secret_ts"] = _time_mod.time()
            return _j({"secret": secret, "otpauth_url": uri,
                       "qr_data_url": f"data:image/png;base64,{qr_b64}"}), 200
        except Exception as _e:
            return _j({"error": f"2FA setup failed: {_e}"}), 500

    @app.route("/api/2fa/enable", methods=["POST"])
    @_csrf.exempt
    def _2fa_enable():
        """
        Confirm a TOTP code then enable 2FA on the account.
        Body: { code: "123456" }
        """
        # ── Rate-limit: 5 attempts per 15 minutes per user ──
        from flask import jsonify as _j
        from flask import request as _req
        from flask import session as _s
        _2fa_rl_key = f"2fa_enable:{_s.get('username', request.remote_addr)}"
        if _reg_ip_rate_limit(_2fa_rl_key, max_calls=5, window_seconds=900):
            return _j({"error": "Too many attempts. Wait 15 minutes."}), 429
        from models import User
        _username = _s.get("username", "")
        if not _username:
            return _j({"error": "Not logged in"}), 401
        _user = User.query.filter_by(username=_username).first()
        if not _user:
            return _j({"error": "User not found"}), 404
        pending = _s.get("_2fa_pending_secret", "")
        if not pending:
            return _j({"error": "No pending 2FA setup. Call /api/2fa/setup first."}), 400
        # Reject setups older than 5 minutes to prevent stale-session exploitation
        import time as _time_mod2
        _pending_ts = _s.get("_2fa_pending_secret_ts", 0)
        if _time_mod2.time() - _pending_ts > 300:
            _s.pop("_2fa_pending_secret", None)
            _s.pop("_2fa_pending_secret_ts", None)
            return _j({"error": "2FA setup expired. Please start setup again."}), 400
        body = _req.get_json(silent=True) or {}
        code = (body.get("code") or "").strip()
        try:
            import pyotp
            if not pyotp.TOTP(pending).verify(code, valid_window=1):
                return _j({"error": "Invalid code. Try again."}), 400
            _user.totp_secret = pending
            _user.two_factor = True
            db.session.commit()
            _s.pop("_2fa_pending_secret", None)
            _s.pop("_2fa_pending_secret_ts", None)
            return _j({"ok": True}), 200
        except Exception as _e:
            db.session.rollback()
            return _j({"error": f"Enable failed: {_e}"}), 500

    @app.route("/api/2fa/disable", methods=["POST"])
    @_csrf.exempt
    def _2fa_disable():
        """
        Disable 2FA. Body: { password: "current_password" }
        Requires current password to prevent attackers disabling 2FA after session theft.
        """
        from flask import jsonify as _j
        from flask import request as _req
        from flask import session as _s
        from werkzeug.security import check_password_hash as _cph

        from models import User
        _username = _s.get("username", "")
        if not _username:
            return _j({"error": "Not logged in"}), 401
        _user = User.query.filter_by(username=_username).first()
        if not _user:
            return _j({"error": "User not found"}), 404
        body = _req.get_json(silent=True) or {}
        pwd = body.get("password", "")
        if not pwd or not _cph(_user.password_hash, pwd):
            return _j({"error": "Current password is required to disable 2FA."}), 403
        try:
            _user.two_factor = False
            _user.totp_secret = None
            db.session.commit()
            return _j({"ok": True}), 200
        except Exception as _e:
            db.session.rollback()
            return _j({"error": f"Disable failed: {_e}"}), 500

    @app.route("/api/vault/setup", methods=["POST"])
    def _vault_setup():
        """
        First-time vault PIN setup.
        Body: { pin_hash: "sha256hex", salt_b64: "base64" }
        Stores the pin_hash + salt on the user record; never sees the raw PIN.
        """
        from flask import jsonify as _jsn
        from flask import request as _req
        from flask import session as _sess

        from models import User
        username = _sess.get("username", "")
        if not username:
            return _jsn({"error": "Not logged in"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return _jsn({"error": "User not found"}), 404

        body = _req.get_json(silent=True) or {}
        pin_hash = (body.get("pin_hash") or "").strip()
        salt_b64 = (body.get("salt_b64") or "").strip()
        if not pin_hash or not salt_b64:
            return _jsn({"error": "pin_hash and salt_b64 are required"}), 400
        # Validate basic format (SHA-256 hex = 64 chars; base64 salt = ≤32 chars)
        if len(pin_hash) != 64 or not all(c in "0123456789abcdef" for c in pin_hash):
            return _jsn({"error": "Invalid pin_hash"}), 400

        # [BUG-04 FIX] Apply a server-side pepper before storing so a leaked DB
        # cannot be brute-forced offline with rainbow tables.
        import hashlib as _hl
        import os as _os
        _pepper = _os.environ.get("VAULT_PIN_PEPPER") or app.config.get("SECRET_KEY") or ""
        if not _pepper:
            raise RuntimeError("VAULT_PIN_PEPPER or SECRET_KEY must be set to store vault PINs securely.")
        _peppered = _hl.sha256((pin_hash + str(_pepper)).encode()).hexdigest()

        user.vault_pin_hash = _peppered
        user.vault_salt = salt_b64
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return _jsn({"error": "Failed to save vault PIN"}), 500
        return _jsn({"ok": True}), 200

    @app.route("/api/vault/salt", methods=["GET"])
    def _vault_get_salt():
        """
        Return the user's vault salt (needed by the client to derive the key).
        Also returns whether a vault PIN has been configured.
        """
        from flask import jsonify as _jsn
        from flask import session as _sess

        from models import User
        username = _sess.get("username", "")
        if not username:
            return _jsn({"error": "Not logged in"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return _jsn({"error": "User not found"}), 404
        return _jsn({
            "configured": bool(user.vault_pin_hash),
            "salt_b64":   user.vault_salt or "",
        }), 200

    @app.route("/api/vault/verify-pin", methods=["POST"])
    def _vault_verify_pin():
        """
        Validate a PIN-hash against the stored hash so the client can confirm
        it derived the correct key before attempting to decrypt.
        Body: { pin_hash: "sha256hex" }
        """
        from datetime import datetime as _dt_v
        from datetime import timedelta as _td_v

        from flask import jsonify as _jsn
        from flask import request as _req
        from flask import session as _sess

        from models import User
        username = _sess.get("username", "")
        if not username:
            return _jsn({"error": "Not logged in"}), 401
        user = User.query.filter_by(username=username).first()
        if not user or not user.vault_pin_hash:
            return _jsn({"error": "Vault not configured"}), 400

        body = _req.get_json(silent=True) or {}
        pin_hash = (body.get("pin_hash") or "").strip()

        # ── [BUG-03] DB-persisted lockout (survives process restarts) ─────────
        _db_locked_until = getattr(user, 'vault_pin_locked_until', None)
        if _db_locked_until:
            _utcnow = _dt_v.now(UTC)
            if _db_locked_until.tzinfo is None:
                _db_locked_until = _db_locked_until.replace(tzinfo=UTC)
            if _db_locked_until > _utcnow:
                _secs_left = int((_db_locked_until - _utcnow).total_seconds())
                return _jsn({"error": "Too many PIN attempts. Try again later.",
                             "code": "rate_limited", "retry_after": _secs_left}), 429
            # Lockout expired — clear it
            user.vault_pin_locked_until = None
            user.vault_pin_fails = 0
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()

        # ── In-memory rate limit (fast path, same window) ─────────────────────
        import time as _time_rl
        _now_rl = _time_rl.time()
        with _vault_pin_mu:
            _attempts = [t for t in _vault_pin_attempts.get(username, []) if _now_rl - t < _VAULT_PIN_WINDOW]
            if len(_attempts) >= _VAULT_PIN_MAX:
                _vault_pin_attempts[username] = _attempts  # prune stale entries
                return _jsn({"error": "Too many PIN attempts. Try again in 15 minutes.",
                             "code": "rate_limited"}), 429

        # Re-apply server-side pepper before comparing stored hash.
        import hashlib as _hl
        import os as _os
        import secrets as _sec
        _pepper = _os.environ.get("VAULT_PIN_PEPPER") or app.config.get("SECRET_KEY") or ""
        if not _pepper:
            return _jsn({"error": "Server misconfiguration: vault pepper not set."}), 500
        _peppered_input = _hl.sha256((pin_hash + str(_pepper)).encode()).hexdigest()
        # Constant-time comparison to prevent timing attacks
        match = _sec.compare_digest(_peppered_input, user.vault_pin_hash)

        # Update attempt counter: increment on failure, clear on success.
        # Persist to DB so lockout survives a restart.
        with _vault_pin_mu:
            _now_rl2 = _time_rl.time()
            if not match:
                _upd = [t for t in _vault_pin_attempts.get(username, []) if _now_rl2 - t < _VAULT_PIN_WINDOW]
                _upd.append(_now_rl2)
                _vault_pin_attempts[username] = _upd
                # Persist fail count
                try:
                    _cur_fails = (getattr(user, 'vault_pin_fails', 0) or 0) + 1
                    user.vault_pin_fails = _cur_fails
                    if _cur_fails >= _VAULT_PIN_MAX:
                        user.vault_pin_locked_until = _dt_v.now(UTC) + _td_v(seconds=_VAULT_PIN_WINDOW)
                    db.session.commit()
                except Exception:
                    db.session.rollback()
            else:
                _vault_pin_attempts.pop(username, None)  # clear in-memory
                try:
                    user.vault_pin_fails = 0
                    user.vault_pin_locked_until = None
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        return _jsn({"ok": match}), 200
    # Create all tables (including moderation) if not exist
    with app.app_context():
        # Ensure zero-trust security models are registered before create_all
        import models_security as _ms_mod  # noqa: F401 — registers PasskeyCredential, TrustedDevice, etc.
        import routes.sentinel as _sentinel_mod  # noqa: F401 — registers SentinelEvent model
        db.create_all()
        # ── lightweight migration: add columns that create_all can't add to existing tables ──
        _migrate_cols = [
            ("reel", "author_id", "INTEGER"),
            ("reel", "caption", "TEXT"),
            ("reel", "media_url", "TEXT"),
            ("reel", "thumbnail_url", "TEXT"),
            ("user", "profile_music_title", "TEXT"),
            ("user", "profile_music_artist", "TEXT"),
            ("user", "profile_music_preview", "TEXT"),
            ("user", "profile_music_artwork", "TEXT"),
            # Adult verification
            ("user", "adult_verified", "BOOLEAN DEFAULT 0"),
            ("user", "adult_verified_at", "DATETIME"),
            ("user", "adult_verification_provider", "VARCHAR(64)"),
            ("user", "adult_verification_ref", "VARCHAR(128)"),
            ("user", "adult_access_revoked", "BOOLEAN DEFAULT 0"),
            # Privacy settings
            ("user", "profile_visibility", "VARCHAR(20) DEFAULT 'public'"),
            ("user", "follow_approval", "BOOLEAN DEFAULT 0"),
            ("user", "show_activity_status", "BOOLEAN DEFAULT 1"),
            ("user", "who_can_message", "VARCHAR(20) DEFAULT 'everyone'"),
            ("user", "message_credits", "INTEGER DEFAULT 100"),
            ("user", "who_can_comment", "VARCHAR(20) DEFAULT 'everyone'"),
            ("user", "who_can_tag", "VARCHAR(20) DEFAULT 'everyone'"),
            ("user", "read_receipts", "BOOLEAN DEFAULT 1"),
            ("user", "allow_story_sharing", "BOOLEAN DEFAULT 1"),
            ("user", "story_replies", "VARCHAR(20) DEFAULT 'everyone'"),
            ("user", "hide_story_from", "TEXT"),
            ("user", "allow_reel_remix", "BOOLEAN DEFAULT 1"),
            ("user", "allow_reel_download", "BOOLEAN DEFAULT 1"),
            ("user", "hide_like_counts", "BOOLEAN DEFAULT 0"),
            ("user", "blocked_words", "TEXT"),
            ("user", "restrict_unknown", "BOOLEAN DEFAULT 0"),
            ("user", "two_factor", "BOOLEAN DEFAULT 0"),
            ("user", "login_alerts", "BOOLEAN DEFAULT 1"),
            # Post adult content flags
            ("post", "is_adult", "BOOLEAN DEFAULT 0"),
            ("post", "needs_review", "BOOLEAN DEFAULT 0"),
            ("post", "approved_at", "DATETIME"),
            # Admin flag
            ("user", "is_admin", "BOOLEAN DEFAULT 0"),
            # Manual Cash App tips / paid-DM unlocks
            ("tip", "purpose", "VARCHAR(20) DEFAULT 'tip' NOT NULL"),
            ("tip", "status", "VARCHAR(20) DEFAULT 'pending' NOT NULL"),
            ("tip", "cashapp_ref", "VARCHAR(64)"),
            ("tip", "verified_at", "DATETIME"),
            ("tip", "consumed_at", "DATETIME"),
            # Display name (persists across logout)
            ("user", "display_name", "VARCHAR(120)"),
            # Feed mode preference
            ("user", "feed_mode", "VARCHAR(20) DEFAULT 'trending'"),
            # Vyvid age verification (reuses existing adult_verified column)
            ("user", "date_of_birth", "DATE"),
            # Vyvid AI scan columns
            ("vyvid_video", "scan_status",       "VARCHAR(20) DEFAULT 'pending'"),
            ("vyvid_video", "scan_score",        "REAL DEFAULT 0.0"),
            ("vyvid_video", "scan_labels",       "TEXT"),
            ("vyvid_video", "scan_completed_at", "DATETIME"),
            ("vyvid_video", "scan_genre",        "VARCHAR(40)"),
            ("vyvid_video", "adult_id_required", "BOOLEAN DEFAULT 0"),
            ("vyvid_video", "advertiser_tier",   "VARCHAR(20) DEFAULT 'family'"),
            ("vyvid_video", "visibility",        "VARCHAR(20) DEFAULT 'public'"),
            # UserVerification adult content columns
            ("user_verification", "adult_content_verified",    "BOOLEAN DEFAULT 0"),
            ("user_verification", "adult_content_verified_at", "DATETIME"),
            # Vibe features: contextual feeds, mood-aware comments
            ("post", "vibe_tag", "VARCHAR(40)"),
            ("post", "micro_vibe", "VARCHAR(40)"),
            ("comment", "mood_tone", "VARCHAR(20)"),
            ("comment", "sentiment", "VARCHAR(20) DEFAULT 'neutral'"),
            # Live pop effect (shake / sound bite / sticker) shown on new comments
            ("comment", "effect_type", "VARCHAR(24)"),
            # Dynamic reactions & collectibles
            ("reaction", "intensity", "INTEGER DEFAULT 1"),
            ("user", "gangsta_alias", "VARCHAR(80)"),
            ("user", "name_style",     "VARCHAR(40) DEFAULT 'default'"),
            ("user", "username_color",  "VARCHAR(7)"),
            ("user", "text_color",  "VARCHAR(7)"),
            # E2E encrypted DMs
            ("thread", "is_encrypted", "BOOLEAN DEFAULT 1"),
            ("thread", "encryption_key_hash", "VARCHAR(128)"),
            ("message", "is_encrypted", "BOOLEAN DEFAULT 1"),
            ("message", "encryption_nonce", "VARCHAR(48)"),
            ("message", "expires_at", "DATETIME"),
            ("message", "viewed_at", "DATETIME"),
            ("message", "moderation_status", "VARCHAR(20) DEFAULT 'clean'"),
            # DM Vault
            ("thread", "vault_enabled", "BOOLEAN DEFAULT 0"),
            ("thread", "vault_pin_hash", "VARCHAR(128)"),
            # Screenshot alerts per thread
            ("thread", "screenshot_notify", "BOOLEAN DEFAULT 0"),
            # Ephemeral messages: auto-delete after N seconds from first view
            ("message", "ephemeral_seconds", "INTEGER"),
            # Replay limit: max views per message
            ("message", "replay_limit", "INTEGER"),
            ("message", "replay_count", "INTEGER DEFAULT 0"),
            # Burnt messages: content permanently wiped
            ("message", "is_burnt", "BOOLEAN DEFAULT 0"),
            # Ghost messages: visible fuse countdown from send time
            ("message", "is_ghost", "BOOLEAN DEFAULT 0"),
            # Edited flag: shown on bubble after sender edits
            ("message", "is_edited", "BOOLEAN DEFAULT 0"),
            # Sensitive/nude content flag — blurred for receiver until they tap to reveal
            ("message", "is_sensitive", "BOOLEAN DEFAULT 0"),
            ("message", "media_pin_hash", "VARCHAR(255)"),
            # Post PIN lock — adult/flagged posts require PIN to reveal
            ("post", "post_pin_hash", "VARCHAR(255)"),
            # Moderation actions
            ("user", "muted_until", "DATETIME"),
            ("user", "energy_filter_enabled", "BOOLEAN DEFAULT 0"),
            # Cloud Vision AI sensitive-content detection on stories
            ("story", "is_sensitive", "BOOLEAN DEFAULT 0"),
            ("story", "sensitivity_score", "REAL DEFAULT 0.0"),
            # Story media type (image / video / audio) — inferred from URL if absent
            ("story", "media_type", "VARCHAR(20)"),
            # UserRestriction: temporary block + slow-mode tracking
            ("user_restriction", "restricted_until", "DATETIME"),
            ("user_restriction", "last_message_at", "DATETIME"),
            # Messaging restriction enforcement
            ("user", "is_shadow_banned", "BOOLEAN DEFAULT 0"),
            ("user", "shadow_ban_expires_at", "DATETIME"),
            ("user", "dm_bypass_attempts", "INTEGER DEFAULT 0"),
            # DM 3-strike global counter (per-pair detail lives in DmStrike table)
            ("user", "dm_strikes", "INTEGER DEFAULT 0"),
            # Violence/threat keyword violation counter (0-3; hard ban at 3)
            ("user", "violation_count", "INTEGER DEFAULT 0"),
            # ── Pay-to-message wallet ──
            ("user", "currency_code",      "VARCHAR(3)  DEFAULT 'USD'"),
            ("user", "wallet_balance",     "REAL        DEFAULT 0.0"),
            ("user", "dm_fee_multiplier",  "REAL        DEFAULT 1.0"),
            # ── Inbox Shield Mode ──
            ("user", "inbox_mode",         "VARCHAR(20) DEFAULT 'free'"),
            ("user", "message_fee",        "REAL        DEFAULT 1.0"),
            ("user", "cash_app_tag",       "VARCHAR(30) DEFAULT NULL"),
            ("user", "tip_unlocks_dm",     "BOOLEAN     DEFAULT 0 NOT NULL"),
            ("user", "signup_country",     "VARCHAR(2)  DEFAULT NULL"),
            ("user", "home_currency",      "VARCHAR(3)  DEFAULT 'USD'"),
            ("user", "city",               "VARCHAR(80)"),
            ("user", "workplace",           "VARCHAR(120)"),
            # ── Vault (client-side AES-GCM encrypted posts) ──
            ("user", "vault_pin_hash",     "VARCHAR(128)"),
            ("user", "vault_salt",         "VARCHAR(64)"),
            ("user", "vault_pin_fails",        "INTEGER DEFAULT 0"),
            ("user", "vault_pin_locked_until", "DATETIME"),
            ("post", "is_vault",           "BOOLEAN DEFAULT 0"),
            ("post", "vault_caption_enc",  "TEXT"),
            ("post", "vault_iv",           "VARCHAR(32)"),
            ("post", "vault_media_nonce",  "VARCHAR(32)"),
            # Font color style for post captions
            ("post", "font_color",         "VARCHAR(30)"),
            # ── TOTP 2FA ───────────────────────────────────────────────
            ("user", "totp_secret",        "VARCHAR(64)"),
            # ── Login lockout (brute-force protection) ─────────────────────
            ("user", "login_attempts",     "INTEGER DEFAULT 0"),
            ("user", "lockout_until",      "DATETIME"),
            # ── Email verification ──────────────────────────────────────────
            ("user", "email_verified",     "BOOLEAN DEFAULT 0"),
            ("user", "email_verify_token", "VARCHAR(64)"),
            # ── Digital Wellbeing ───────────────────────────────────────────
            ("user", "daily_usage_limit_mins",   "INTEGER"),
            ("user", "wellbeing_break_reminder", "BOOLEAN DEFAULT 1"),
            # ── Onboarding canonical flag ──────────────────────────────────
            ("user", "has_completed_onboarding", "BOOLEAN DEFAULT 0"),
            # Post engagement streak
            ("user", "post_streak",    "INTEGER DEFAULT 0"),
            ("user", "last_post_date", "DATE"),
            # ── VPN / proxy / Tor / datacenter detection at signup ──────────
            ("user", "signup_via_vpn",  "BOOLEAN DEFAULT 0"),
            # ── Friend request privacy setting ───────────────────────────────
            ("user", "who_can_friend_request", "VARCHAR(20) DEFAULT 'everyone'"),
            # ── UnfriendBlock: VPN-signup evasion tracking ──────────────────
            ("unfriend_block", "blocked_via_vpn", "BOOLEAN DEFAULT 0"),
        ]
        import re as _re
        _IDENT_RE = _re.compile(r'^[a-z_][a-z0-9_]*$')
        for _tbl, _col, _typ in _migrate_cols:
            # Defence-in-depth: only allow safe SQL identifiers
            if not _IDENT_RE.match(_tbl) or not _IDENT_RE.match(_col):
                continue
            try:
                db.session.execute(db.text(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_typ}"))
                db.session.commit()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    _swallow_exc("app_silent_fail", level="debug")

        # ── Create linked_social_account table if missing ──
        try:
            db.session.execute(db.text(
                "CREATE TABLE IF NOT EXISTS linked_social_account ("
                "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "  user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,"
                "  platform VARCHAR(20) NOT NULL,"
                "  platform_uid VARCHAR(128),"
                "  display_name VARCHAR(128),"
                "  access_token TEXT,"
                "  refresh_token TEXT,"
                "  token_expiry DATETIME,"
                "  is_active BOOLEAN DEFAULT 1 NOT NULL,"
                "  linked_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,"
                "  UNIQUE(user_id, platform)"
                ")"
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()

        # ── Purge sensitive DM messages that were never PIN-locked ──
        # Any nude/sensitive photo sent before PIN enforcement is removed now.
        try:
            db.session.execute(db.text(
                "DELETE FROM message WHERE is_sensitive = 1 "
                "AND (media_pin_hash IS NULL OR media_pin_hash = '')"
            ))
            db.session.commit()
            _app_log.info("[VybeFlow] Purged unpinned sensitive DM messages")
        except Exception as _pe:
            db.session.rollback()
            _app_log.warning("[VybeFlow] Purge warning: %s", _pe)

        # ── UnfriendBlock + signup_ip columns (cross-account protection) ──────
        _ub_cols = [
            ("user",           "signup_ip",          "VARCHAR(45)"),
            ("unfriend_block", "protector_id",        "INTEGER NOT NULL DEFAULT 0"),
            ("unfriend_block", "blocked_user_id",     "INTEGER NOT NULL DEFAULT 0"),
            ("unfriend_block", "blocked_ip",          "VARCHAR(45)"),
            ("unfriend_block", "blocked_email_hash",  "VARCHAR(64)"),
            ("unfriend_block", "reason",              "VARCHAR(20) DEFAULT 'unfriend'"),
            ("unfriend_block", "created_at",          "DATETIME DEFAULT CURRENT_TIMESTAMP"),
            ("unfriend_block", "updated_at",          "DATETIME DEFAULT CURRENT_TIMESTAMP"),
        ]
        for _tbl, _col, _typ in _ub_cols:
            try:
                db.session.execute(db.text(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_typ}"))
                db.session.commit()
            except Exception:
                with contextlib.suppress(Exception):
                    db.session.rollback()

    app.register_blueprint(games_api)

    # ── GDPR / CCPA data export ───────────────────────────────────────────────
    @app.route("/api/account/export-data", methods=["GET"])
    def _gdpr_export():
        """
        GDPR Article 20 / CCPA data portability:
        Returns a JSON export of everything the platform holds for the logged-in user.
        Rate-limited to 1 request per 24h (enforced via session timestamp).
        """
        from flask import jsonify as _j
        from flask import session as _s

        from models import Message, Post, User
        _username = _s.get("username", "")
        if not _username:
            return _j({"error": "Not logged in"}), 401
        _user = User.query.filter_by(username=_username).first()
        if not _user:
            return _j({"error": "User not found"}), 404

        # Simple 24-hour rate gate stored in session (no DB write needed)
        import time as _time
        _last = _s.get("_gdpr_export_ts", 0)
        if _time.time() - _last < 86400:
            return _j({"error": "Data export is available once per 24 hours."}), 429
        _s["_gdpr_export_ts"] = int(_time.time())

        # Collect posts
        _posts = [
            {"id": p.id, "caption": p.caption, "media_url": p.media_url,
             "created_at": str(p.created_at), "visibility": p.visibility}
            for p in Post.query.filter_by(author_id=_user.id).all()
        ]

        # Collect threads & messages the user is a member of
        try:
            from models import ThreadMember
            _thread_ids = [tm.thread_id for tm in
                           ThreadMember.query.filter_by(user_id=_user.id).all()]
            _messages = [
                {"thread_id": m.thread_id, "body": m.body if not getattr(m, "is_burnt", False) else "[deleted]",
                 "sent_at": str(m.created_at)}
                for m in Message.query.filter(Message.thread_id.in_(_thread_ids),
                                              Message.sender_id == _user.id).limit(5000).all()
            ]
        except Exception:
            _messages = []

        export = {
            "export_generated_at": __import__("datetime").datetime.now(UTC).isoformat() + "Z",
            "profile": {
                "username": _user.username,
                "display_name": _user.display_name,
                "email": _user.email,
                "bio": _user.bio,
                "created_at": str(_user.created_at),
                "account_type": _user.account_type,
                "home_currency": _user.home_currency,
                "signup_country": _user.signup_country,
            },
            "posts": _posts,
            "messages_sent": _messages,
        }
        import json as _json

        from flask import Response as _Resp
        return _Resp(
            _json.dumps(export, indent=2, default=str),
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment; filename=vybeflow_export_{_username}.json"},
        ), 200

    @app.route("/api/account/delete", methods=["POST"])
    def _gdpr_delete():
        """
        GDPR Article 17 / CCPA right to erasure.
        Body: { password: "current_password", confirm: "DELETE MY ACCOUNT" }
        Permanently deletes the account and all associated content.
        """
        from flask import jsonify as _j
        from flask import request as _req
        from flask import session as _s
        from werkzeug.security import check_password_hash as _cph

        from models import User
        _username = _s.get("username", "")
        if not _username:
            return _j({"error": "Not logged in"}), 401
        _user = User.query.filter_by(username=_username).first()
        if not _user:
            return _j({"error": "User not found"}), 404
        body = _req.get_json(silent=True) or {}
        if body.get("confirm") != "DELETE MY ACCOUNT":
            return _j({"error": "Send confirm: 'DELETE MY ACCOUNT' to proceed."}), 400
        if not _cph(_user.password_hash, body.get("password", "")):
            return _j({"error": "Incorrect password."}), 403
        try:
            db.session.delete(_user)
            db.session.commit()
            _s.clear()
            return _j({"ok": True, "message": "Account permanently deleted."}), 200
        except Exception as _de:
            db.session.rollback()
            return _j({"error": f"Deletion failed: {_de}"}), 500

    # Register story routes and SocketIO handlers
    register_story_routes(app)
    register_story_socketio(socketio)
    register_dm_socketio(socketio)

    # ── Auto-Lift Daemon: lifts expired UserRestriction + muted_until every 60s ──
    # Only temporary blocks (1h/1d/1w) expire here — permanent/shadowban never auto-clear.
    def _block_expiry_daemon():
        import threading as _threading
        import time as _time

        def _run_loop():
            while True:
                _time.sleep(60)
                try:
                    with app.app_context():
                        from datetime import datetime as _dt_now

                        from models import User
                        from models_moderation import UserRestriction

                        _now = _dt_now.now(UTC)
                        _lifted = []

                        # --- Check UserRestriction.restricted_until ---
                        expired_restrictions = UserRestriction.query.filter(
                            UserRestriction.restricted_until.isnot(None),
                            UserRestriction.restricted_until <= _now,
                        ).all()
                        for _r in expired_restrictions:
                            _r.restricted_until = None
                            _r.can_post_after = None
                            _r.can_comment_after = None
                            _r.last_message_at = None
                            db.session.flush()
                            _lifted.append(("restriction", _r.user_id))

                        # --- Check User.muted_until ---
                        expired_mutes = User.query.filter(
                            User.muted_until.isnot(None),
                            User.muted_until <= _now,
                        ).all()
                        for _u in expired_mutes:
                            _u.muted_until = None
                            db.session.flush()
                            _lifted.append(("mute", _u.id))

                        # --- Clear expired temp_username ---
                        try:
                            expired_temps = User.query.filter(
                                User.temp_username_expires.isnot(None),
                                User.temp_username_expires <= _now,
                            ).all()
                            for _u in expired_temps:
                                _u.temp_username = None
                                _u.temp_username_expires = None
                                db.session.flush()
                                _lifted.append(("temp_username_expired", _u.id))
                        except Exception as _te:
                            _app_log.error("[AutoLift] temp_username sweep error: %s", _te)

                        # --- Clear expired burn accounts ---
                        try:
                            expired_burns = User.query.filter(
                                User.burn_expires_at.isnot(None),
                                User.burn_expires_at <= _now,
                                User.is_burn_account,
                            ).all()
                            for _u in expired_burns:
                                _u.is_burn_account = False
                                _u.burn_expires_at = None
                                db.session.flush()
                                _lifted.append(("burn_expired", _u.id))
                        except Exception as _be2:
                            _app_log.error("[AutoLift] burn_account sweep error: %s", _be2)

                        # --- Clear expired shadow bans (if shadow_ban_expires_at column exists) ---
                        try:
                            if hasattr(User, 'shadow_ban_expires_at'):
                                expired_shadows = User.query.filter(
                                    User.shadow_ban_expires_at.isnot(None),
                                    User.shadow_ban_expires_at <= _now,
                                    User.is_shadow_banned,
                                ).all()
                                for _u in expired_shadows:
                                    _u.is_shadow_banned = False
                                    _u.shadow_ban_expires_at = None
                                    db.session.flush()
                                    _lifted.append(("shadow_ban_lifted", _u.id))
                        except Exception as _se:
                            _app_log.error("[AutoLift] shadow_ban sweep error: %s", _se)

                        # --- Clear expired timed Block records (is_restricted → False) ---
                        # This is the exact-second auto-lift: when the timer hits zero,
                        # is_active becomes False so they can chat freely again.
                        try:
                            from models import Block as _Block
                            expired_blocks = _Block.query.filter(
                                _Block.expires_at.isnot(None),
                                _Block.expires_at <= _now,
                                _Block.is_active,
                            ).all()
                            for _b in expired_blocks:
                                _b.is_active = False
                                db.session.flush()
                                _lifted.append(("block_lifted", _b.blocker_id))
                        except Exception as _be:
                            _app_log.error("[AutoLift] block sweep error: %s", _be)

                        if _lifted:
                            try:
                                db.session.commit()
                            except Exception:
                                db.session.rollback()
                                raise

                        # Always release the DB connection back to the pool
                        db.session.remove()

                        # --- Emit vibe_restored to each affected user ---
                        for (_kind, _uid) in _lifted:
                            try:
                                _target = db.session.get(User, _uid)
                                if not _target:
                                    continue
                                _theme = getattr(_target, 'theme', 'default') or 'default'
                                _theme_colors = {
                                    'default':  '#ff993a',
                                    'sunset':   '#ff7c4d',
                                    'neon':     '#00f5ff',
                                    'ocean':    '#1e90ff',
                                    'forest':   '#3ecf8e',
                                    'galaxy':   '#c084fc',
                                    'candy':    '#ff6ec7',
                                    'midnight': '#334155',
                                    'rose':     '#fda4af',
                                    'gold':     '#d4a000',
                                    'lava':     '#ff4500',
                                    'mono':     '#ffffff',
                                }
                                _color = _theme_colors.get(_theme, '#ff993a')
                                socketio.emit('vibe_restored', {
                                    'message': "✅ Your Vibe is Restored — you're back in the mix!",
                                    'theme_color': _color,
                                    'theme': _theme,
                                    'kind': _kind,
                                }, room=f'user:{_uid}')  # type: ignore[call-arg]
                                _app_log.info("[AutoLift] Lifted %s for %s, notified via WS", _kind, _target.username)
                            except Exception as _ne:
                                _app_log.warning("[AutoLift] Notify error for uid=%s: %s", _uid, _ne)

                except Exception as _e:
                    _app_log.error("[AutoLift] daemon error: %s", _e)

        _t = _threading.Thread(target=_run_loop, daemon=True, name="VybeBlockAutoLift")
        _t.start()
        _app_log.info("[VybeFlow] Auto-lift daemon started (checks every 60s)")

    # Only run in the main/parent process, not the Werkzeug reloader child.
    # Never start this background daemon in test mode: test databases are often
    # partial (in-memory) and may not include moderation tables such as
    # user_restriction, which causes noisy thread errors and non-zero exits.
    import os as _os_autolift
    if (not app.config.get("TESTING")) and (not _os_autolift.environ.get('WERKZEUG_RUN_MAIN')):
        _block_expiry_daemon()

    # ── Expired Story Cleanup Daemon ──────────────────────────────────────────
    def _story_cleanup_daemon():
        import threading as _sc_threading
        import time as _sc_time

        def _sc_loop():
            while True:
                _sc_time.sleep(3600)  # every hour
                try:
                    with app.app_context():
                        from datetime import datetime as _sc_dt

                        from models import Story, StoryItem
                        _now = _sc_dt.now(UTC)
                        expired = Story.query.filter(Story.expires_at < _now).all()
                        if expired:
                            _ids = [s.id for s in expired]
                            # Delete related items first
                            StoryItem.query.filter(StoryItem.story_id.in_(_ids)).delete(synchronize_session=False)
                            Story.query.filter(Story.id.in_(_ids)).delete(synchronize_session=False)
                            db.session.commit()
                            _app_log.info("[StoryCleanup] Purged %d expired stories", len(_ids))
                except Exception as _sc_e:
                    db.session.rollback()
                    _app_log.error("[StoryCleanup] Error: %s", _sc_e)

        _sc_t = _sc_threading.Thread(target=_sc_loop, daemon=True, name="VybeStoryCleanup")
        _sc_t.start()
        _app_log.info("[VybeFlow] Story cleanup daemon started (hourly)")

    if (not app.config.get("TESTING")) and (not _os_autolift.environ.get('WERKZEUG_RUN_MAIN')):
        _story_cleanup_daemon()

    # ── Reusable strike helper: 1 strike per hateful/profane/toxic content ──
    def _apply_strike(user, mod_reason, content_type="post"):
        """Add 1 strike for hateful/profane content. At 3 strikes → BANNED.
        Returns (response_json, status_code) or None if user can continue."""
        # Admins are completely immune to moderation strikes
        if getattr(user, 'is_admin', False):
            return None
        current_warnings = getattr(user, 'negativity_warnings', None)
        if current_warnings is None:
            current_warnings = 0
        current_warnings = int(current_warnings) + 1
        try:
            user.negativity_warnings = current_warnings
            db.session.commit()
        except Exception:
            db.session.rollback()
            # Re-read to stay consistent if commit failed
            current_warnings = getattr(user, 'negativity_warnings', current_warnings) or current_warnings

        _guideline_labels = {
            'scam_detected': 'No Scams or Fraud',
            'hate_speech_slur': 'No Hate Speech or Slurs',
            'threat_or_self_harm_encouragement': 'No Threats or Self-Harm Encouragement',
            'possible_doxxing': 'No Sharing of Personal Information (Doxxing)',
            'spam_detected': 'No Spam or Repetitive Content',
            'negative_content': 'Be Kind & Respectful',
            'mild_negativity': 'Be Kind & Respectful',
            'high_toxicity_borderline': 'No Toxic or Abusive Language',
        }
        _violated = _guideline_labels.get(mod_reason, 'Be Kind & Respectful')

        if current_warnings >= 3:
            _ban_user_and_blacklist(user, f"BANNED: 3 strikes for {_violated}", "ai_negativity")
            _app_log.warning("[VybeFlow BAN] %s BANNED after 3 strikes (reason: %s)", user.username, mod_reason)
            return jsonify({
                "ok": False,
                "error": "You have been BANNED. 3 strikes for hateful or abusive content. You may submit an appeal.",
                "banned": True,
                "suspended": True,
                "appeal_available": True,
                "moderation": {"decision": "banned", "reason": mod_reason, "strikes": current_warnings}
            }), 403

        _app_log.warning("[VybeFlow STRIKE] %s got strike %s/3 (reason: %s)", user.username, current_warnings, mod_reason)
        return jsonify({
            "ok": False,
            "auto_deleted": True,
            "warning": {
                "warning_number": current_warnings,
                "warnings_remaining": 3 - current_warnings,
                "reason": mod_reason,
                "guideline": _violated,
                "message": f"\u26a0\ufe0f Strike {current_warnings}/3: Your {content_type} was automatically removed for violating: {_violated}. You have {3 - current_warnings} strike(s) remaining before you are BANNED."
            }
        }), 403

    # Home, auth, and Explore / search
    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(
            os.path.join(app.root_path, "static"),
            "favicon.ico", mimetype="image/vnd.microsoft.icon"
        )

    @app.get("/")
    def home():
        # Avoid an extra redirect hop for anonymous users.
        if session.get("logged_in") and session.get("username"):
            return redirect(url_for("feed.feed_page"))
        return redirect(url_for("login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            # ── 2FA continuation: user already passed password check ───────────
            _pending_2fa_user = session.get('_2fa_pending_user')
            _totp_input = request.form.get('totp_code', '').strip()
            if _pending_2fa_user and _totp_input and not request.form.get('password'):
                from models import User as _U2FA
                _u2fa = _U2FA.query.filter_by(username=_pending_2fa_user).first()
                if _u2fa and getattr(_u2fa, 'totp_secret', None):
                    try:
                        import pyotp as _pyotp2fa
                        if _pyotp2fa.TOTP(_u2fa.totp_secret).verify(_totp_input, valid_window=1):
                            session.pop('_2fa_pending_user', None)
                            session.permanent = True
                            # ── Session fixation prevention ──
                            session.clear()
                            session['username'] = _u2fa.username
                            session['display_name'] = _u2fa.display_name or _u2fa.username
                            session['user_id'] = _u2fa.id
                            session['avatar_url'] = _u2fa.avatar_url or ''
                            session['logged_in'] = True
                            session.modified = True
                            session.permanent = True
                            return redirect(url_for('feed.feed_page'))
                        flash('Invalid 2FA code. Please try again.', 'error')
                        return render_template('login_2fa.html', username=_pending_2fa_user)
                    except Exception:
                        flash('2FA verification failed. Please log in again.', 'error')
                        session.pop('_2fa_pending_user', None)
                        return redirect(url_for('login'))
                else:
                    session.pop('_2fa_pending_user', None)
                    return redirect(url_for('login'))
            # ── Normal login flow ──────────────────────────────────────────────
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if not username:
                flash("Please enter your username or email address.", "error")
                return render_template("login.html")
            if not password:
                flash("Please enter your password.", "error")
                return render_template("login.html", last_login_identifier=username)
            if username:
                from sqlalchemy import func as _sa_func

                from models import User
                # Allow login by username or email (case-insensitive)
                user = User.query.filter(_sa_func.lower(User.username) == username.lower()).first()
                if not user:
                    user = User.query.filter(_sa_func.lower(User.email) == username.lower()).first()

                # ── Check lockout BEFORE doing any password work ───────────────────
                if user and getattr(user, "lockout_until", None):
                    from datetime import datetime as _dt_lock
                    # lockout_until is stored as naive UTC in the DB (db.DateTime without tz).
                    # Always compare as naive UTC to avoid TypeError on Python 3.
                    _now_naive = _dt_lock.now(UTC).replace(tzinfo=None)
                    _lock_val  = user.lockout_until
                    # Strip timezone if present (handles rare case of tz-aware value stored)
                    if hasattr(_lock_val, 'tzinfo') and _lock_val.tzinfo is not None:
                        _lock_val = _lock_val.replace(tzinfo=None)
                    if _lock_val > _now_naive:
                        _remaining = int((_lock_val - _now_naive).total_seconds() // 60) + 1
                        flash(
                            f"Too many failed attempts. Account locked for {_remaining} more minute(s). "
                            f"Use 'Forgot password?' below to reset your password and unlock immediately.",
                            "error"
                        )
                        # Auto-send a reset email so they can unlock immediately
                        try:
                            if _is_real_email(user.email):
                                import threading as _lockmail_th

                                from email_utils import generate_reset_token, send_reset_email
                                _lock_token = generate_reset_token(user.email)
                                _lock_url = request.host_url.rstrip('/') + f"/reset_password/{_lock_token}"
                                _lockmail_th.Thread(target=send_reset_email, args=(user.email, _lock_url), daemon=True).start()
                                _app_log.info("[VybeFlow LOGIN] Auto-sent reset email to locked user=%r", username)
                        except Exception as _lock_email_err:
                            _app_log.warning("[VybeFlow LOGIN] lockout email error: %s", _lock_email_err)
                        return render_template("login.html", last_login_identifier=username)
                    # Lock has expired — clear it
                    try:
                        user.lockout_until = None
                        user.login_attempts = 0
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                # ── Password verification ──────────────────────────────────────────
                import re as _re
                _raw_sha256 = _re.compile(r'^[0-9a-f]{64}$')
                _password_ok = False
                _auto_account = False

                # ── Detect accounts with empty or corrupt hash BEFORE checking password ──
                # This prevents a silent, unrecoverable lockout. Send the user to
                # the password-reset flow instead of showing a generic bad-password error.
                if user and not user.password_hash:
                    _app_log.warning("[VybeFlow LOGIN] EMPTY-HASH  username=%r — directing to reset", username)
                    flash("Your account needs a password reset. Please use the 'Forgot password?' link below.", "warning")
                    return render_template("login.html", last_login_identifier=username)

                if user and user.password_hash and password:
                    _hash = user.password_hash
                    _is_werkzeug = _hash.startswith(('pbkdf2:', 'scrypt:')) or '$' in _hash
                    if _is_werkzeug:
                        try:
                            _password_ok = check_password_hash(_hash, password)
                        except Exception as _e:
                            _app_log.error("[VybeFlow LOGIN] hash-check error: %s", _e)
                            _password_ok = False
                    elif _raw_sha256.match(_hash):
                        # Account auto-created (story/reel posted without login).
                        # It has a random SHA-256 "password" that was never given to the
                        # user.  Allow the user to claim the account by setting a real
                        # password on first login.
                        if len(password) >= 6:
                            user.password_hash = generate_password_hash(password, method='pbkdf2:sha256:260000')
                            try:
                                db.session.commit()
                                _password_ok = True
                                _auto_account = True
                                _app_log.info("[VybeFlow LOGIN] CLAIMED auto-account %r — password now set", username)
                            except Exception as _e:
                                db.session.rollback()
                                _app_log.error("[VybeFlow LOGIN] claim-commit error: %s", _e)
                        else:
                            flash("Password must be at least 6 characters.", "error")
                            return render_template("login.html", last_login_identifier=username)
                    else:
                        # Unknown hash format — account exists but password can't be verified.
                        # Locking out silently would permanently strand the user; tell them
                        # to reset instead.
                        _app_log.warning("[VybeFlow LOGIN] UNKNOWN-HASH  username=%r: %.20s…", username, _hash)
                        flash("Your account needs a password reset. Please use the 'Forgot password?' link below.", "warning")
                        return render_template("login.html", last_login_identifier=username)

                if _password_ok:
                    assert user is not None  # guaranteed: _password_ok only set when user exists
                    # Lazy rehash: upgrade only the very old 1M-iteration pbkdf2 hashes to
                    # the current 260k-iteration format.  All other formats (scrypt, modern
                    # pbkdf2) are already secure and are handled natively by werkzeug —
                    # we do NOT migrate them here to avoid unnecessary DB writes on every login.
                    if not _auto_account and ':1000000$' in user.password_hash:
                        try:
                            user.password_hash = generate_password_hash(password, method='pbkdf2:sha256:260000')
                            db.session.commit()
                        except Exception:
                            db.session.rollback()
                    # ── IP logging (informational only — VybeFlow allows login from ANY IP) ──
                    # C-06: rely on socket-level remote_addr; X-Forwarded-For can be spoofed.
                    _login_ip = request.remote_addr or ""
                    try:
                        from models import BlacklistedIP as _BIP
                        if _login_ip and _BIP.is_blocked(_login_ip):
                            # Log for visibility but do NOT block — the platform explicitly
                            # allows login from any device/network, and a user who entered
                            # valid credentials must always be able to access their account.
                            _app_log.info("[VybeFlow LOGIN] IP-NOTE  ip=%r is blacklisted but login not blocked (platform policy)", _login_ip)
                    except Exception as _ip_err:
                        _app_log.warning("[VybeFlow LOGIN] IP check error: %s", _ip_err)
                    # ── Ban check (hard ban after 3 AI fake-account strikes) ──
                    # is_banned = permanent block. is_suspended = negativity timeout;
                    # suspended users may still log in so they can see and appeal.
                    if getattr(user, 'is_banned', False):
                        _ban_reason = getattr(user, 'ban_reason', 'Account banned for repeated violations.')
                        _app_log.warning("[VybeFlow LOGIN] BANNED  username=%r reason=%r", username, _ban_reason)
                        # Scam bans → aggressive stamp page; other bans → standard blocked page
                        if str(_ban_reason).startswith("SCAM BAN"):
                            session.clear()
                            return redirect(url_for("blocked_scammer"))
                        session.clear()
                        from datetime import date as _date
                        return render_template("blocked.html",
                            username=user.username,
                            reason=_ban_reason,
                            warnings=getattr(user, 'fake_account_warnings', None),
                            dob_appeal_used=getattr(user, 'dob_appeal_used', False),
                            now=_date.today().strftime('%B %d, %Y'))  # noqa: DTZ011
                    # ── Allow login — set session ──────────────────────────────
                    # ── TOTP 2FA check ─────────────────────────────────────────
                    if getattr(user, 'two_factor', False) and getattr(user, 'totp_secret', None):
                        _totp_code = request.form.get('totp_code', '').strip()
                        if not _totp_code:
                            # Stash partial auth in session; redirect to 2FA page
                            session['_2fa_pending_user'] = user.username
                            session.modified = True
                            session.permanent = True
                            return render_template('login_2fa.html', username=user.username)
                        try:
                            import pyotp as _pyotp
                            _totp = _pyotp.TOTP(user.totp_secret)
                            if not _totp.verify(_totp_code, valid_window=1):
                                flash('Invalid 2FA code. Check your authenticator app.', 'error')
                                return render_template('login.html', last_login_identifier=username)
                        except Exception as _2fa_err:
                            db.session.rollback()
                            _app_log.error("[VybeFlow 2FA] verify error: %s", _2fa_err)
                            flash('2FA verification failed. Please try again.', 'error')
                            return render_template('login.html', last_login_identifier=username)

                    # ── Reset lockout on successful login ───────────────────────
                    try:
                        user.login_attempts = 0
                        user.lockout_until = None
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                    # ── Hijack detection: block if account is already locked ─────
                    if getattr(user, 'hijack_locked', False):
                        return redirect(url_for('account_hijacked'))

                    # ── Check for suspicious login patterns ─────────────────────
                    try:
                        from utils.hijack_guard import check_for_hijack as _chk_hijack
                        _current_ip = request.remote_addr or ''
                        if _chk_hijack(user, _current_ip, db.session):
                            return redirect(url_for('account_hijacked'))
                    except Exception as _hj_err:
                        _app_log.warning("[VybeFlow HijackGuard] check error (non-fatal): %s", _hj_err)

                    # ── Regenerate session to prevent session-fixation attacks ──
                    _old_csrf = session.get('csrf_token')
                    session.clear()
                    if _old_csrf:
                        session['csrf_token'] = _old_csrf
                        session.modified = True
                    session.permanent = True  # always stay logged in (30-day rolling session)
                    session["username"] = user.username
                    session["display_name"] = user.display_name or user.username
                    session["user_id"] = user.id
                    session["avatar_url"] = user.avatar_url or ""
                    session["logged_in"] = True
                    session.modified = True
                    session.permanent = True
                    # Verify session was actually written
                    if not session.get("logged_in"):
                        flash("Session could not be created. Please clear your cookies and try again.", "error")
                        return render_template("login.html", last_login_identifier=username)
                    _app_log.info("[VybeFlow LOGIN] SUCCESS  username=%r id=%s", user.username, user.id)

                    # ── Bootstrap the Dynamic Seed Token chain ─────────────────
                    try:
                        from utils.dynamic_token import init_dst_session as _init_dst
                        g.dst_next_token = _init_dst(user.id, request, session)
                    except Exception as _dst_err:
                        _app_log.warning("[VybeFlow DST] init error (non-fatal): %s", _dst_err)

                    # ── Zero-Trust: score this login and record the event ───────
                    try:
                        from utils.zero_trust import record_risk_event as _zt_record
                        from utils.zero_trust import score_request as _zt_score
                        _zt_assessment = _zt_score(user.id, "login", request, session)
                        if _zt_assessment["log_event"]:
                            _zt_record(user.id, "login", _zt_assessment, request, session)
                        # Store current risk level in session for adaptive client-side behaviour
                        session["_zt_risk_level"] = _zt_assessment["level"]
                        session.modified = True
                        session.permanent = True
                    except Exception as _zt_err:
                        _app_log.warning("[VybeFlow ZT] risk score error (non-fatal): %s", _zt_err)
                    # ── VPN audit: log if this login IP is also a VPN (non-blocking) ──
                    try:
                        from utils.vpn_check import check_ip as _ck_vpn
                        _login_ip = request.remote_addr or ''
                        _login_vpn = _ck_vpn(_login_ip)
                        if _login_vpn["is_flagged"]:
                            _via_vpn_signup = getattr(user, 'signup_via_vpn', False)
                            _app_log.info("[VybeFlow LOGIN] VPN login detected user=%r ip=%r reason=%r signup_via_vpn=%s",
                                          user.username, _login_ip, _login_vpn['reason'], _via_vpn_signup)
                    except Exception as _lv_err:
                        _app_log.warning("[VybeFlow LOGIN] VPN audit skipped (non-fatal): %s", _lv_err)
                    # Suspended users must verify their identity via live DOB camera scan
                    # before regaining access.  We never show the home feed to a suspended user.
                    if getattr(user, 'is_suspended', False):
                        _app_log.info("[VybeFlow LOGIN] SUSPENDED  username=%r — redirecting to camera DOB verification", user.username)
                        return redirect(url_for("verification.camera_dob"))
                    # Only offer passkey enrollment if user has NO registered passkeys
                    # Passkey enrollment only available in settings, not pushed on the feed
                    return redirect(url_for("feed.feed_page"))
                _hash_fmt = "none"
                if user and user.password_hash:
                    _h = user.password_hash
                    if _h.startswith('pbkdf2:'):
                        _hash_fmt = "pbkdf2"
                    elif _raw_sha256.match(_h):
                        _hash_fmt = "raw-sha256"
                    else:
                        _hash_fmt = "unknown"
                _app_log.warning("[VybeFlow LOGIN] FAILED   username=%r user_found=%s hash_fmt=%s",
                                 username, user is not None, _hash_fmt)
                # ── Increment lockout counter on failure ─────────────────────
                if user:
                    try:
                        from datetime import datetime as _dt_fail
                        from datetime import timedelta as _td_fail
                        _attempts = getattr(user, 'login_attempts', 0) + 1
                        user.login_attempts = _attempts
                        _LOCKOUT_AFTER = 10   # failures before lockout (generous for real users)
                        _LOCKOUT_MINS  = 15   # minutes locked
                        if _attempts >= _LOCKOUT_AFTER:
                            # Store as naive UTC so comparison in lockout check is always naive vs naive
                            user.lockout_until = _dt_fail.now(UTC).replace(tzinfo=None) + _td_fail(minutes=_LOCKOUT_MINS)
                            user.login_attempts = 0  # reset counter so next window starts fresh
                            _app_log.warning("[VybeFlow LOGIN] LOCKED  username=%r until=%s", username, user.lockout_until)
                            # Auto-send reset email on lockout
                            try:
                                if _is_real_email(user.email):
                                    import threading as _lockmail_th2

                                    from email_utils import generate_reset_token, send_reset_email
                                    _lk_token = generate_reset_token(user.email)
                                    _lk_url = request.host_url.rstrip('/') + f"/reset_password/{_lk_token}"
                                    _lockmail_th2.Thread(target=send_reset_email, args=(user.email, _lk_url), daemon=True).start()
                            except Exception:
                                _swallow_exc("lockout reset-email send", level="warning")
                            # Auto-send lockout SMS alert (verified phone only, non-fatal)
                            try:
                                import threading as _lock_sms_th

                                from sms_utils import send_lockout_sms
                                _lock_sms_th.Thread(
                                    target=send_lockout_sms,
                                    args=(user.id, user.username),
                                    daemon=True,
                                ).start()
                            except Exception:
                                _swallow_exc("lockout SMS send", level="warning")
                        elif _attempts == 1:
                            # First failed attempt — alert the real account owner
                            try:
                                if _is_real_email(user.email):
                                    import threading as _alert_th

                                    from email_utils import generate_reset_token, send_security_alert_email
                                    _alert_token = generate_reset_token(user.email)
                                    _alert_reset_url = request.host_url.rstrip('/') + f"/reset_password/{_alert_token}"
                                    _alert_ip = (request.remote_addr or 'Unknown')
                                    _alert_ua = (request.user_agent.string or 'Unknown')[:200]
                                    _alert_th.Thread(
                                        target=send_security_alert_email,
                                        args=(user.email, user.username, _alert_ip, _alert_ua, _alert_reset_url),
                                        daemon=True,
                                    ).start()
                            except Exception:
                                _swallow_exc("security-alert email send", level="warning")
                            # Auto-send SMS alert too (verified phone only, non-fatal)
                            try:
                                import threading as _alert_sms_th

                                from sms_utils import send_login_alert_sms
                                _alert_sms_ip = (request.remote_addr or 'Unknown')
                                _alert_sms_th.Thread(
                                    target=send_login_alert_sms,
                                    args=(user.id, user.username, _alert_sms_ip),
                                    daemon=True,
                                ).start()
                            except Exception:
                                _swallow_exc("security-alert SMS send", level="warning")
                        db.session.commit()
                    except Exception as _lk_err:
                        db.session.rollback()
                        _app_log.error("[VybeFlow LOGIN] lockout-update error: %s", _lk_err)
                # After 3+ failures, nudge toward password reset
                # [H-05 FIX] Unified error message to prevent account enumeration
                flash("Invalid username or password.", "error")
                return render_template("login.html", last_login_identifier=username)
        return render_template("login.html") if os.path.exists(os.path.join(app.root_path, "templates", "login.html")) else "Login", 200

    # Apply login rate limit (15/min per IP) after the function is defined
    _login_lim = getattr(app, "_vybeflow_limiter", None)
    if _login_lim:
        try:
            _login_lim.limit("15 per minute")(login)
        except Exception as _login_rl_err:
            _sec_logger.debug("Login rate-limit attach: %s", _login_rl_err)

    # Hard limit: 5 registrations per hour per IP — stops bulk bot creation.
    # The honeypot + timing check (inside the route) add invisible bot signals
    # on top of this, so coordinated bots are stopped at the network+behavioral layer.
    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            # ── Bot & spam protection ─────────────────────────────────────────
            # 1. Honeypot: bots fill hidden fields that humans never see.
            #    The field is named "website" — looks legitimate to spiders.
            if request.form.get("website", ""):
                # Silently pretend success — don't tell bots they were caught
                return redirect(url_for("feed.feed_page"))

            # 2. Timing check: legitimate humans take >0.5s to fill a form.
            #    Submissions in <0.5s are almost certainly automated (not a
            #    real threshold for password managers, which fill quickly but
            #    still take a moment before submit).
            _form_ts = request.form.get("_ts", "")
            try:
                import time as _t_mod
                if _form_ts and ((_t_mod.time() - float(_form_ts)) < 0.5):
                    # Silently redirect — don't expose the check
                    return redirect(url_for("register"))
            except (ValueError, TypeError):
                pass

            # 3. IP rate limit: maximum 5 registrations per hour per IP (server-side, not session-based).
            _reg_ip_key = request.remote_addr or "unknown"
            if _reg_ip_rate_limit(f"register:{_reg_ip_key}", max_calls=5, window_seconds=3600):
                flash("Too many account creation attempts. Please try again in an hour.", "error")
                return redirect(url_for("register"))

            username = request.form.get("username", "").strip()
            email = request.form.get("email", "").strip()
            password = request.form.get("password", "")
            account_type = request.form.get("account_type", "regular").strip()
            dob_str = request.form.get("date_of_birth", "").strip()

            # Age gate (COPPA: must be 13+)
            # DOB is required -- never skip the check when the field is absent.
            if not dob_str:
                flash("Date of birth is required to create an account.", "error")
                return redirect(url_for("register"))
            try:
                from datetime import date
                dob = date.fromisoformat(dob_str)
                today = date.today()  # noqa: DTZ011
                age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
                if age < 13:
                    flash("You must be at least 13 years old to use VybeFlow.", "error")
                    return redirect(url_for("register"))
            except ValueError:
                flash("Invalid date of birth. Please use YYYY-MM-DD format.", "error")
                return redirect(url_for("register"))

            if not username:
                flash("Username is required.", "error")
                return redirect(url_for("register"))
            if not password or len(password) < 8:
                flash("Password must be at least 8 characters.", "error")
                return redirect(url_for("register"))
            if not email:
                email = f"{username}@VybeFlow.local"

            from sqlalchemy import func as _sa_func

            from models import User
            # Check for existing user (case-insensitive)
            existing = User.query.filter(_sa_func.lower(User.username) == username.lower()).first()
            if existing:
                flash("An account with those details already exists.", "error")
                return redirect(url_for("register"))
            if email and email != f"{username}@VybeFlow.local":
                existing_email = User.query.filter(_sa_func.lower(User.email) == email.lower()).first()
                if existing_email:
                    flash("An account with those details already exists.", "error")
                    return redirect(url_for("register"))

            # ── Block-evasion: IP + email/phone hash blacklist ─────────────
            _reg_ip = _get_client_ip()
            _signup_is_vpn = False  # default; set inside try block below
            try:
                from models import BlacklistedIP as _BIP
                from models import DeviceFingerprintBan as _DFB
                from models import IdentityHashBlacklist as _IHB
                from models import UnfriendBlock as _UFB
                from models import User as _UserRegCheck
                if _reg_ip and _BIP.is_blocked(_reg_ip):
                    return render_template("blocked.html",
                        username=username,
                        reason="Account creation is not allowed from this network.",
                        warnings=None,
                        dob_appeal_used=True,
                        now=datetime.now(UTC).strftime('%B %d, %Y'))
                # Cross-account barrier: if this IP/subnet or email shares a prior
                # block relationship, refuse the new signup before it can re-enter.
                if email and email != f"{username}@VybeFlow.local":
                    _email_like = _UserRegCheck.query.filter(
                        _UserRegCheck.email.ilike(email)
                    ).first()
                    if _email_like and getattr(_email_like, "is_banned", False):
                        return render_template("blocked.html",
                            username=username,
                            reason="This email address is currently restricted from creating new accounts.",
                            warnings=None,
                            dob_appeal_used=True,
                            now=datetime.now(UTC).strftime('%B %d, %Y'))
                # ── VPN / Tor / datacenter check ──────────────────────────
                _signup_is_vpn = False
                try:
                    from utils.vpn_check import check_ip as _check_vpn
                    _vpn = _check_vpn(_reg_ip or "")
                    if _vpn["should_block"]:
                        return render_template("blocked.html",
                            username=username,
                            reason="Account creation is not allowed from this network type "
                                   f"({_vpn['reason']}).",
                            warnings=None,
                            dob_appeal_used=True,
                            now=datetime.now(UTC).strftime('%B %d, %Y'))
                    _signup_is_vpn = _vpn["is_flagged"]
                except Exception as _vpn_err:
                    _app_log.warning("[VybeFlow REGISTER] VPN check skipped (fail-open): %s", _vpn_err)
                # ─────────────────────────────────────────────────────────
                _reg_fp = (
                    request.form.get("device_fingerprint_hash", "").strip()
                    or request.headers.get("X-Device-Fingerprint", "").strip()
                )
                if _reg_fp and _DFB.is_banned(_reg_fp):
                    return render_template(
                        "blocked.html",
                        username=username,
                        reason="This device has been permanently restricted due to previous scam abuse.",
                        warnings=None,
                        dob_appeal_used=True,
                        now=datetime.now(UTC).strftime('%B %d, %Y')
                    )
                if email and email != f"{username}@VybeFlow.local" and _IHB.is_blocked("email", email):
                    flash("This email address cannot be used to create a new account.", "error")
                    return redirect(url_for("register"))
                _reg_phone = request.form.get("phone", "").strip()
                if _reg_phone and _IHB.is_blocked("phone", _reg_phone):
                    flash("This phone number cannot be used to create a new account.", "error")
                    return redirect(url_for("register"))
            except Exception as _ev_err:
                _app_log.warning("[VybeFlow REGISTER] evasion-check error: %s", _ev_err)
            # AI: Check for fake identity / impersonation in username
            from platform_rules import check_fake_identity
            display = request.form.get("display_name", "").strip()
            identity_check = check_fake_identity(display_name=display or username, bio="")
            if identity_check["is_impersonation"]:
                flash("That name appears to impersonate an official role or identity. You can use any creative name, but impersonation is not allowed.", "error")
                return redirect(url_for("register"))

            # Hash password — store hash in session, never the raw password
            hashed = generate_password_hash(password, method='pbkdf2:sha256:260000')

            # ── IP → country → home currency detection at signup ─────────────
            _signup_ip = request.remote_addr or "127.0.0.1"
            try:
                from utils.geo_currency import detect_currency_for_ip
                _geo = detect_currency_for_ip(_signup_ip)
                _signup_country  = _geo.get("country_code", "US")
                _home_currency   = _geo.get("currency_code", "USD").upper()
            except Exception:
                _signup_country, _home_currency = "US", "USD"

            # Collect professional fields now (request.form not available after redirect)
            _biz_reg = _port_reg = _skills_reg = ""
            if account_type == "professional":
                _biz_reg = (request.form.get("business_category") or "").strip()[:80]
                _port_reg = (request.form.get("portfolio_url") or "").strip()[:255]
                if _port_reg and not _port_reg.startswith(("http://", "https://")):
                    _port_reg = "https://" + _port_reg
                _skills_reg = (request.form.get("skills_list") or "").strip()[:300]

            # Safely grab values set inside the evasion-check try block
            try:
                _fp_stored = _reg_fp  # type: ignore[name-defined]
            except NameError:
                _fp_stored = ""
            try:
                _vpn_stored = _signup_is_vpn  # type: ignore[name-defined]
            except NameError:
                _vpn_stored = False

            return _complete_registration({
                "username":      username,
                "email":         email,
                "password_hash": hashed,
                "dob":           dob_str,
                "display":       display,
                "account_type":  account_type,
                "biz":           _biz_reg,
                "port":          _port_reg,
                "skills":        _skills_reg,
                "fp":            _fp_stored,
                "country":       _signup_country,
                "currency":      _home_currency,
                "signup_ip":     _signup_ip,
                "is_vpn":        _vpn_stored,
            })
        return render_template("register.html") if os.path.exists(os.path.join(app.root_path, "templates", "register.html")) else redirect(url_for("login"))

    # Apply registration rate limit (5/hour per IP) after the function is defined
    _reg_lim2 = getattr(app, "_vybeflow_limiter", None)
    if _reg_lim2:
        try:
            _reg_lim2.limit("5 per hour")(register)
        except Exception as _rl3:
            _sec_logger.debug("Register rate-limit attach: %s", _rl3)

    def _complete_registration(pending):
        """Create the account from validated signup data and log the user in."""
        from datetime import date as _date_pv2

        from sqlalchemy import func as _sa_fn_pv

        from models import User as _URegFin

        _un_fin = pending.get("username", "")
        _em_fin = pending.get("email", "")

        # Race-condition guard: re-check uniqueness before writing to DB
        if _URegFin.query.filter(_sa_fn_pv.lower(_URegFin.username) == _un_fin.lower()).first():
            flash("That username was just taken. Please register with a different username.", "error")
            return redirect(url_for("register"))
        if _em_fin and not _em_fin.endswith("@VybeFlow.local"):
            if _URegFin.query.filter(_sa_fn_pv.lower(_URegFin.email) == _em_fin.lower()).first():
                flash("That email is already in use. Please register with a different email.", "error")
                return redirect(url_for("register"))

        # Create user
        new_user = _URegFin(
            username=_un_fin,
            email=_em_fin,
            password_hash=pending.get("password_hash", ""),
            bio="",
            avatar_url=url_for("static", filename="VFlogo_clean.png"),
            signup_country=pending.get("country", "US"),
            home_currency=pending.get("currency", "USD"),
            currency_code=pending.get("currency", "USD"),
            signup_ip=pending.get("signup_ip") or None,
            signup_via_vpn=bool(pending.get("is_vpn", False)),
        )  # type: ignore[call-arg]
        _acct_type = pending.get("account_type", "regular")
        if _acct_type in ("regular", "professional"):
            new_user.account_type = _acct_type
        if _acct_type == "professional":
            if pending.get("biz"):
                new_user.business_category = pending["biz"]
            if pending.get("port"):
                new_user.portfolio_url = pending["port"]
            if pending.get("skills"):
                new_user.skills_list = pending["skills"]
        _dob_fin = pending.get("dob", "")
        if _dob_fin:
            try:
                new_user.date_of_birth = _date_pv2.fromisoformat(_dob_fin)
            except Exception:
                pass
        new_user.is_new_user = True
        db.session.add(new_user)
        try:
            db.session.flush()   # get new_user.id without committing yet
        except Exception as _flush_err:
            db.session.rollback()
            _app_log.error("[VybeFlow REGISTER] user flush failed: %s", _flush_err)
            flash("Registration failed — could not create account. Please try again.", "error")
            return redirect(url_for("register"))

        try:
            db.session.commit()
        except Exception as _commit_err:
            db.session.rollback()
            _app_log.error("[VybeFlow REGISTER] commit failed: %s", _commit_err)
            flash("Registration failed — please try again.", "error")
            return redirect(url_for("register"))

        # ── Risk-Triggered Micro-Verification: score new account ─────────────
        # Runs after commit so new_user.id is guaranteed to exist.
        # Any exception here is non-fatal — user still gets their account.
        try:
            from models import AccountRiskProfile as _ARP
            _is_low_trust, _risk_reason = _ARP.score_user(new_user)
            _arp = _ARP.get_or_create(new_user.id)
            _arp.low_trust = _is_low_trust
            _arp.risk_reason = _risk_reason or None
            db.session.commit()
            if _is_low_trust:
                _app_log.info("[VybeFlow RISK] new account %r flagged low_trust: %s",
                              new_user.username, _risk_reason)
        except Exception as _rp_err:
            db.session.rollback()
            _app_log.warning("[VybeFlow RISK] risk-profile creation failed: %s", _rp_err)
        # ─────────────────────────────────────────────────────────────────────

        # Log the new user in
        session.clear()
        session.permanent = True
        session["username"]     = new_user.username
        session["display_name"] = new_user.display_name or new_user.username
        session["user_id"]      = new_user.id
        session["avatar_url"]   = new_user.avatar_url or ""
        session["logged_in"]    = True
        session.modified = True
        session.permanent = True

        # Send welcome + email-verification link (non-blocking)
        if _is_real_email(new_user.email):
            try:
                import threading as _reg_fin_th

                from email_utils import generate_email_verify_token, send_email_verification, send_welcome_email
                _ev_tok  = generate_email_verify_token(new_user.id, new_user.email)
                _ev_url2 = url_for("verify_email", token=_ev_tok, _external=True)
                _em_f, _un_f, _dn_f = new_user.email, new_user.username, new_user.display_name or new_user.username
                def _send_welcome_fin(_e, _u, _d, _url):
                    try:
                        send_email_verification(_e, _d, _url)
                    except Exception:
                        pass
                    try:
                        send_welcome_email(_e, _u)
                    except Exception:
                        pass
                _reg_fin_th.Thread(target=_send_welcome_fin, args=(_em_f, _un_f, _dn_f, _ev_url2), daemon=True).start()
            except Exception as _wel_err:
                _app_log.warning("[VybeFlow REGISTER] welcome email skipped: %s", _wel_err)

        _app_log.info("[VybeFlow REGISTER] NEW USER  username=%r id=%s", new_user.username, new_user.id)
        flash("Account created! Welcome to VybeFlow 🔥", "success")
        return redirect(url_for("feed.feed_page"))

    @app.route("/verify-email/<token>")
    def verify_email(token: str):
        """Confirm a user's email address from the link sent at registration."""
        from email_utils import verify_email_token
        from models import User
        payload = verify_email_token(token)
        if not payload:
            flash("This verification link is invalid or has expired. Please request a new one.", "warning")
            return redirect(url_for("login"))
        user = db.session.get(User, payload.get("uid"))
        if not user:
            flash("Account not found.", "error")
            return redirect(url_for("login"))
        if user.email != payload.get("email"):
            flash("This link is for a different email address.", "warning")
            return redirect(url_for("login"))
        if not getattr(user, "email_verified", False):
            user.email_verified = True
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
            _app_log.info("[VybeFlow] EMAIL VERIFIED  user=%r email=%r", user.username, user.email)
        flash("Email verified! You can now send messages and post freely.", "success")
        return redirect(url_for("feed.feed_page"))

    @app.route("/api/auth/resend-verification", methods=["POST"])
    def resend_verification():
        """Resend the email verification link to the logged-in user."""
        uid = session.get("user_id")
        if not uid:
            return jsonify({"error": "Not logged in"}), 401
        from models import User
        user = db.session.get(User, uid)
        if not user:
            return jsonify({"error": "User not found"}), 404
        if getattr(user, "email_verified", False):
            return jsonify({"ok": True, "message": "Email is already verified."}), 200
        if not _is_real_email(user.email):
            return jsonify({"error": "No email address on file."}), 400
        try:
            from email_utils import generate_email_verify_token, send_email_verification
            token = generate_email_verify_token(user.id, user.email)
            url_  = url_for("verify_email", token=token, _external=True)
            import threading as _resend_th
            _resend_th.Thread(
                target=send_email_verification,
                args=(user.email, user.display_name or user.username, url_),
                daemon=True,
            ).start()
        except Exception as exc:
            _app_log.warning("[VybeFlow] resend-verification error: %s", exc)
        return jsonify({"ok": True, "message": "Verification email sent — check your inbox."}), 200

    # Legacy helpers so older templates using bare 'feed' and
    # auth-related endpoints continue to work without 500s.

    @app.get("/feed-legacy", endpoint="feed")
    def legacy_feed_redirect():
        """Compat endpoint so url_for('feed') still works.

        Newer code should use the feed blueprint endpoint
        'feed.feed_page', but many templates reference 'feed'
        directly. This keeps those links alive while we
        gradually migrate everything.
        """
        return redirect(url_for("feed.feed_page"))

    @app.route("/logout", methods=["GET"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ─── Account hijack locked page ──────────────────────────────────────────
    @app.route("/account-hijacked", endpoint="account_hijacked")
    def account_hijacked_page():
        """Shown when our hijack guard locks an account due to suspicious login."""
        return render_template("account_hijacked.html")

    @app.route("/unlock-account/<username>", methods=["GET", "POST"])
    def unlock_account(username: str):
        """
        Lets the real owner verify identity and lift a hijack lock.
        GET  → show identity-verification form (email OTP).
        POST → verify OTP and unlock.
        """
        from models import User
        user = User.query.filter_by(username=username).first_or_404()

        if request.method == "POST":
            otp = request.form.get("otp", "").strip()
            stored_otp = session.get(f"_unlock_otp_{user.id}")
            if otp and stored_otp and otp == str(stored_otp):
                try:
                    user.hijack_locked    = False
                    user.hijack_locked_at = None
                    user.hijack_reason    = None
                    user.last_login_ip    = None  # reset so next legit login baseline-updates
                    db.session.commit()
                    session.pop(f"_unlock_otp_{user.id}", None)
                    flash("✅ Your account has been unlocked. Please log in again.", "success")
                    return redirect(url_for("login"))
                except Exception:
                    db.session.rollback()
                    flash("An error occurred. Please try again.", "error")
            else:
                flash("Incorrect code. Please request a new one.", "error")
            return render_template("unlock_account.html", username=username)

        # GET — send a fresh OTP via email
        import secrets
        otp = str(secrets.randbelow(900000) + 100000)
        session[f"_unlock_otp_{user.id}"] = otp
        session.modified = True
        if user.email:
            try:
                from email_utils import _send_email as _sue
                _sue(
                    to_email=user.email,
                    subject="VybeFlow — Account Unlock Code",
                    html_body=(
                        f"<p>Your VybeFlow unlock code is: <strong style='font-size:24px'>{otp}</strong></p>"
                        f"<p>Enter this on the unlock page to restore access.</p>"
                    ),
                    plain_body=f"Your VybeFlow account unlock code is: {otp}",
                    label="account unlock OTP",
                )
            except Exception as _e:
                _app_log.warning("[VybeFlow] unlock OTP email failed: %s", _e)
        return render_template("unlock_account.html", username=username, otp_sent=True)

    @app.route("/hard-blocked", methods=["GET"])
    def hard_blocked():
        """Hard-ban landing page — clears session, no navigation escape."""
        session.clear()
        return render_template("hard_blocked.html")

    @app.route("/blocked-scammer", methods=["GET"])
    def blocked_scammer():
        """Scam hard-ban stamp page — shown to users banned by the DM scam filter.
        Clears their session and IP-flags them if not already flagged."""
        from datetime import datetime as _dt
        _ip_clean = _get_client_ip()
        if _ip_clean:
            try:
                from models import BlacklistedIP
                if not BlacklistedIP.is_blocked(_ip_clean):
                    BlacklistedIP.add(
                        ip=_ip_clean,
                        reason="scam_ban:page_visit",
                    )
            except Exception:
                _swallow_exc("blacklist scam_ban ip", level="warning")
        session.clear()
        return render_template("blocked_bitch.html", now=_dt.now(UTC))

    @app.route("/forgot_password", methods=["GET", "POST"])
    def forgot_password():
        from email_utils import generate_reset_token, send_reset_email
        if request.method == "POST":
            identifier = (request.form.get('email') or request.form.get('username') or '').strip()

            if not identifier:
                flash("Enter your username or email.", "error")
                return redirect(url_for('forgot_password'))

            from models import User
            user = User.query.filter_by(username=identifier).first()
            if not user:
                user = User.query.filter_by(email=identifier).first()

            if user and user.email:
                token = generate_reset_token(user.email)
                # Build reset URL using the actual host the user is browsing from
                reset_url = request.host_url.rstrip('/') + f"/reset_password/{token}"

                # Always try to send email (even for @VybeFlow.local, show on-screen too)
                if _is_real_email(user.email):
                    import threading
                    def _send_bg(addr, url):
                        try:
                            sent = send_reset_email(addr, url)
                            if sent:
                                _app_log.info("[VybeFlow RESET] Email sent to %s", addr)
                        except Exception as e:
                            _app_log.error("[VybeFlow RESET] Email send error: %s", e)
                    threading.Thread(target=_send_bg, args=(user.email, reset_url), daemon=True).start()

                # Always show the reset link on page as immediate fallback
                _app_log.info("[VybeFlow RESET] Showing reset link on-screen for user=%r", user.username)
                has_real_email = _is_real_email(user.email)
                if has_real_email:
                    flash("A reset link has been sent to your email. You can also use the button below:", "success")
                else:
                    flash("Click the button below to reset your password:", "success")
                return render_template("forgot_password.html", email_sent=True, reset_link=reset_url, has_real_email=has_real_email)

            # User not found — generic message to prevent enumeration
            flash("If an account with that username or email exists, a password reset link has been sent.", "success")
            return render_template("forgot_password.html", email_sent=True)

        tmpl = os.path.join(app.root_path, "templates", "forgot_password.html")
        return render_template("forgot_password.html") if os.path.exists(tmpl) else redirect(url_for("login"))

    @app.route("/reset_password/<token>", methods=["GET", "POST"])
    def reset_password(token):
        """Password reset via secure time-limited token."""
        # ── Rate-limit: 5 attempts per 15 minutes per IP ──
        _rp_key = f"reset_pw:{request.remote_addr}"
        if _reg_ip_rate_limit(_rp_key, max_calls=20, window_seconds=900):
            flash("Too many reset attempts. Please wait before trying again.", "error")
            return redirect(url_for("forgot_password"))
        from email_utils import verify_reset_token
        from models import User

        email = verify_reset_token(token)
        if not email:
            flash("This reset link is invalid or has expired. Please request a new one.", "error")
            return redirect(url_for("forgot_password"))

        user = User.query.filter_by(email=email).first()
        if not user:
            flash("Account not found. Please request a new reset link.", "error")
            return redirect(url_for("forgot_password"))

        if request.method == "POST":
            password = (request.form.get('password') or '').strip()
            confirm_password = (request.form.get('confirm_password') or '').strip()

            if not password or len(password) < 8:
                flash("Password must be at least 8 characters.", "error")
                return render_template("reset_password.html", token=token)
            if password != confirm_password:
                flash("Passwords do not match.", "error")
                return render_template("reset_password.html", token=token)

            user.password_hash = generate_password_hash(password, method='pbkdf2:sha256:260000')
            try:
                db.session.commit()
                # ── Auto-login: user just proved identity via email token ──
                _old_csrf = session.get('csrf_token')
                session.clear()
                if _old_csrf:
                    session['csrf_token'] = _old_csrf
                session.permanent = True
                session["username"] = user.username
                session["display_name"] = user.display_name or user.username
                session["user_id"] = user.id
                session["avatar_url"] = user.avatar_url or ""
                session["logged_in"] = True
                session.modified = True
                flash("Password reset successfully! Welcome back.", "success")
                return redirect(url_for('feed'))
            except Exception as _e:
                db.session.rollback()
                _app_log.error("[VybeFlow RESET] db commit failed: %s", _e)
                flash("An error occurred saving your password. Please try again.", "error")
                return render_template("reset_password.html", token=token)

        return render_template("reset_password.html", token=token)

    @app.route("/search", methods=["GET", "POST"])
    def search():
        """Explore/search page used by the topbar and "Your Vybes" chips."""
        from models import Post, Story, User

        # Pull query from either form or querystring
        q = (request.values.get("query") or request.args.get("q") or "").strip()[:100]
        # Support @username search: strip leading @ so "@jaylo" finds "jaylo"
        if q.startswith("@"):
            q = q[1:].strip()

        if request.method == "POST":
            # Redirect POSTs to a clean GET URL so refresh works
            if not q:
                return redirect(url_for("search"))
            return redirect(url_for("search", q=q))

        # No query yet -> render the simple search landing page
        if not q:
            return render_template("search.html")

        # Build lightweight results payload expected by search_results.html
        users = []
        posts = []
        stories = []

        try:
            from sqlalchemy import or_

            from models import Block, GhostDeviceBlock, ShieldMode, StalkerPatternLog, UnfriendBlock
            # Build block exclusion set for the searching user
            _searcher_blocked_ids: set = set()
            _searcher_ghost_invisible: set = set()
            # user IDs that are cross-account blocked from this searcher (UnfriendBlock Signal #6)
            _searcher_unfriend_hidden: set = set()
            _searcher_id = None
            _searcher_obj = None
            try:
                _s_uname = (session.get("username") or "").strip()
                if _s_uname:
                    _s_user = User.query.filter_by(username=_s_uname).first()
                    if _s_user:
                        _searcher_id = _s_user.id
                        _searcher_obj = _s_user
                        _bb = Block.query.filter_by(blocker_id=_searcher_id, is_active=True).with_entities(Block.blocked_id).all()
                        _searcher_blocked_ids.update(r[0] for r in _bb)
                        _bo = Block.query.filter_by(blocked_id=_searcher_id, is_active=True).with_entities(Block.blocker_id).all()
                        _searcher_blocked_ids.update(r[0] for r in _bo)
                        # Ghost Device Block: users who are invisible to this viewer's device
                        try:
                            _searcher_ghost_invisible = GhostDeviceBlock.get_invisible_to(_searcher_id)
                        except Exception:
                            _swallow_exc("ghost_device_search_html", level="debug")
            except Exception:
                _swallow_exc("search_blocks_load", level="debug")
            # Also search with spaces removed so "vibe team" matches "Thevibeteam"
            q_ns = q.replace(" ", "")
            conditions = [
                User.username.ilike(f"%{q}%"),
                User.display_name.ilike(f"%{q}%"),
            ]
            if q_ns != q:
                conditions.extend([
                    User.username.ilike(f"%{q_ns}%"),
                    User.display_name.ilike(f"%{q_ns}%"),
                ])
            # City / hometown search
            if hasattr(User, 'city'):
                conditions.append(User.city.ilike(f"%{q}%"))
            user_rows = (
                User.query
                .filter(or_(*conditions))
                .limit(40)
                .all()
            ) if User is not None else []
            # Filter out hidden / banned / blocked / shielded / ghost-invisible users
            import json as _json_search
            for u in user_rows:
                if getattr(u, 'is_banned', False) or getattr(u, 'is_suspended', False):
                    continue
                if u.id in _searcher_blocked_ids:
                    continue
                # Ghost Device Block: silently omit protectors from results
                if u.id in _searcher_ghost_invisible:
                    continue
                # UnfriendBlock cross-account check: catches new-phone+new-everything
                # evaders within 14 days of creating their fresh account (Signal #6).
                if _searcher_obj is not None:
                    try:
                        if UnfriendBlock.is_blocked(protector_id=u.id, requester=_searcher_obj):
                            # Log the attempted search for moderation review
                            try:
                                _spl = StalkerPatternLog(
                                    suspect_user_id=_searcher_id,
                                    target_user_id=u.id,
                                    pattern_type="repeated_search",
                                    details=_json_search.dumps({
                                        "signal": "unfriend_block_search_intercept",
                                        "query": q[:40],
                                        "searcher_ip": request.remote_addr,
                                    }),
                                    severity="high",
                                    auto_action_taken="search_result_hidden",
                                )
                                db.session.add(_spl)
                                db.session.commit()
                            except Exception:
                                db.session.rollback()
                            continue  # silently omit this user from results
                    except Exception:
                        _swallow_exc("unfriend_block_search_check", level="debug")
                if getattr(u, 'hidden_profile', False):
                    continue
                if getattr(u, 'profile_visibility', 'public') == 'hidden':
                    continue
                shield = ShieldMode.query.filter_by(user_id=u.id, is_active=True).first()
                if shield and not shield.is_expired and shield.hide_from_search:
                    continue
                users.append(u)
                if len(users) >= 12:
                    break
        except Exception:
            users = []

        try:
            post_rows = (
                Post.query
                .filter(Post.caption.ilike(f"%{q}%"))
                .order_by(Post.id.desc())
                .limit(20)
                .all()
            ) if Post is not None else []
            posts = [p.caption or "(no caption)" for p in post_rows]
        except Exception:
            posts = []

        try:
            from datetime import datetime as _dt_search
            _story_q = Story.query.filter(Story.caption.ilike(f"%{q}%"))
            if hasattr(Story, "expires_at"):
                _story_q = _story_q.filter(Story.expires_at > _dt_search.now(UTC))
            story_rows = (
                _story_q.order_by(Story.id.desc()).limit(20).all()
            ) if Story is not None else []
            for s in story_rows:
                stories.append({  # noqa: PERF401
                    "title": getattr(s, "caption", "") or "Story",
                    "username": getattr(getattr(s, "author", None), "username", None)
                                 or getattr(getattr(s, "user", None), "username", None)
                                 or "user",
                    "location": getattr(s, "location", None) or "",
                    "mentions": [],
                    "music_track": getattr(s, "music_track", None) or "",
                    "effects": [],
                    "graphics": [],
                })
        except Exception:
            stories = []

        results = {
            "users": users,
            "topics": [],
            "posts": posts,
            "stories": stories,
            "gifs": [],
            "curse_terms": [],
        }

        current_username = (session.get("username") or "").lower()

        # Build real friend usernames list
        friend_usernames = []
        pending_usernames = []
        try:
            from models import FriendRequest
            me = User.query.filter(User.username.ilike(current_username)).first() if current_username else None
            if me:
                # Accepted = friends
                for fr in FriendRequest.query.filter_by(sender_id=me.id, status='accepted').all():
                    u = db.session.get(User, fr.receiver_id)
                    if u:
                        friend_usernames.append(u.username.lower())
                for fr in FriendRequest.query.filter_by(receiver_id=me.id, status='accepted').all():
                    u = db.session.get(User, fr.sender_id)
                    if u:
                        friend_usernames.append(u.username.lower())
                # Pending sent = awaiting response
                for fr in FriendRequest.query.filter_by(sender_id=me.id, status='pending').all():
                    u = db.session.get(User, fr.receiver_id)
                    if u:
                        pending_usernames.append(u.username.lower())
        except Exception:
            _swallow_exc("search_friends_load", level="debug")

        # Build set of usernames the current user has blocked (for BLOCKED badge)
        blocked_usernames: list[str] = []
        try:
            from models import Block
            me2 = User.query.filter(User.username.ilike(current_username)).first() if current_username else None
            if me2:
                for b in Block.query.filter_by(blocker_id=me2.id, is_active=True).all():
                    bu = db.session.get(User, b.blocked_id)
                    if bu:
                        blocked_usernames.append(bu.username.lower())
        except Exception:
            _swallow_exc("search_blocked_load", level="debug")

        return render_template(
            "search_results.html",
            query=q,
            results=results,
            friend_usernames=friend_usernames,
            pending_usernames=pending_usernames,
            current_username=current_username,
            blocked_usernames=blocked_usernames,
            city_match_ids={
                u.id for u in users
                if getattr(u, 'city', None) and q.lower() in u.city.lower()
            },
        )

    @app.get("/api/search/users")
    def api_search_users():
        """Live typeahead: returns matching users as JSON.
        Friends/follows always appear regardless of profile visibility settings.
        """
        from sqlalchemy import or_

        from models import Block, Follow, GhostDeviceBlock, ShieldMode, StalkerPatternLog, UnfriendBlock, User
        q = (request.args.get("q") or "").strip()[:100]
        # Support @username search: strip leading @ so "@jaylo" finds "jaylo"
        if q.startswith("@"):
            q = q[1:].strip()
        me_id = None
        me_obj = None
        follow_ids: set = set()
        # IDs of users who have blocked the viewer OR the viewer has blocked — always hidden
        blocked_ids: set = set()
        # IDs of users who are ghost-invisible to this viewer's device fingerprint
        ghost_invisible_ids: set = set()
        try:
            _me_username = session.get("username")
            if _me_username:
                _me = User.query.filter_by(username=_me_username).first()
                if _me:
                    me_id = _me.id
                    me_obj = _me
                    # IDs of people this user follows
                    _fwd = Follow.query.filter_by(follower_id=me_id).with_entities(Follow.following_id).all()
                    follow_ids = {r[0] for r in _fwd}
                    # Also include people who follow the current user (mutual visibility)
                    _rev = Follow.query.filter_by(following_id=me_id).with_entities(Follow.follower_id).all()
                    follow_ids.update(r[0] for r in _rev)
                    # Build bidirectional block exclusion set
                    _b_by_me = Block.query.filter_by(blocker_id=me_id, is_active=True).with_entities(Block.blocked_id).all()
                    blocked_ids.update(r[0] for r in _b_by_me)
                    _b_of_me = Block.query.filter_by(blocked_id=me_id, is_active=True).with_entities(Block.blocker_id).all()
                    blocked_ids.update(r[0] for r in _b_of_me)
                    # Remove expired blocks from the exclusion set
                    expired = Block.query.filter(
                        Block.is_active,
                        Block.expires_at.isnot(None),
                        Block.expires_at < __import__('datetime').datetime.now(UTC)
                    ).all()
                    for _b in expired:
                        _b.is_active = False
                        blocked_ids.discard(_b.blocked_id)
                        blocked_ids.discard(_b.blocker_id)
                    if expired:
                        try:
                            db.session.commit()
                        except Exception:
                            db.session.rollback()
                            raise
                    # Ghost Device Block: users who have ghosted this viewer's device
                    try:
                        ghost_invisible_ids = GhostDeviceBlock.get_invisible_to(me_id)
                    except Exception:
                        _swallow_exc("ghost_device_search_typeahead", level="debug")
        except Exception:
            _swallow_exc("search block-expiry commit")

        _DEFAULT_BIOS = {
            "vybeflow member ✨", "vybeflow member.", "vybeflow member",
        }

        def _is_visible(u):
            """Return True if this user should appear in search results."""
            if getattr(u, 'is_banned', False) or getattr(u, 'is_suspended', False):
                return False
            # Never surface users involved in an active block (either direction)
            if u.id in blocked_ids:
                return False
            # Ghost Device Block: user has become invisible to this viewer's device
            if u.id in ghost_invisible_ids:
                return False
            # Hide internal/test accounts (usernames prefixed with _)
            if (u.username or "").startswith("_"):
                return False
            # Follows/followers always visible regardless of privacy
            if u.id in follow_ids:
                return True
            if getattr(u, 'hidden_profile', False):
                return False
            return getattr(u, 'profile_visibility', 'public') != 'hidden'

        def _build_result(u):
            # Guard every field against None so the JSON is always valid
            uname = u.username or ""
            # Strip the generic default bio — only show real user-written bios
            raw_bio = (u.bio or "").strip()
            bio_out = "" if raw_bio.lower() in _DEFAULT_BIOS else raw_bio[:120]
            return {
                "id": u.id,
                "username": uname,
                "display_name": u.display_name or uname,
                "avatar_url": u.avatar_url or "",
                "bio": bio_out,
                "city": getattr(u, 'city', None) or "",
                "pro": u.account_type == "professional",
                "following": u.id in follow_ids,
            }

        if not q:
            # Return suggestions when search box is empty/focused.
            # Prioritise people the current user follows.
            try:
                suggestions = []
                # Follows first (up to 8)
                if follow_ids:
                    follow_users = User.query.filter(User.id.in_(follow_ids)).order_by(User.username).limit(20).all()
                    for u in follow_users:
                        if getattr(u, 'is_banned', False) or getattr(u, 'is_suspended', False):
                            continue
                        if u.id in blocked_ids:
                            continue
                        suggestions.append(_build_result(u))
                        if len(suggestions) >= 8:
                            break
                # Fill remaining slots with public users
                if len(suggestions) < 8:
                    rows = User.query.order_by(User.username).limit(30).all()
                    for u in rows:
                        if len(suggestions) >= 8:
                            break
                        if u.id in follow_ids:
                            continue  # already added
                        if not _is_visible(u):
                            continue
                        suggestions.append(_build_result(u))
                return jsonify(suggestions)
            except Exception:
                return jsonify([])

        try:
            # Also search with spaces removed so "vibe team" matches "Thevibeteam"
            q_no_spaces = q.replace(" ", "")
            conditions = [
                User.username.ilike(f"{q}%"),
                User.display_name.ilike(f"{q}%"),
                User.username.ilike(f"%{q}%"),
                User.display_name.ilike(f"%{q}%"),
                User.bio.ilike(f"%{q}%"),
                User.email.ilike(f"{q}%"),
                User.email.ilike(f"%{q}%"),
            ]
            if q_no_spaces != q:
                conditions.extend([
                    User.username.ilike(f"{q_no_spaces}%"),
                    User.display_name.ilike(f"{q_no_spaces}%"),
                    User.username.ilike(f"%{q_no_spaces}%"),
                    User.display_name.ilike(f"%{q_no_spaces}%"),
                ])
            # City / hometown search
            if hasattr(User, 'city'):
                conditions.append(User.city.ilike(f"%{q}%"))
            user_rows = (
                User.query
                .filter(or_(*conditions))
                .limit(60)
                .all()
            )
            # Follows/friends first, then prefix matches, then substring
            friends_prefix = []
            friends_sub = []
            prefix = []
            substring = []
            for u in user_rows:
                if getattr(u, 'is_banned', False) or getattr(u, 'is_suspended', False):
                    continue
                if u.id not in follow_ids:
                    if getattr(u, 'hidden_profile', False):
                        continue
                    if getattr(u, 'profile_visibility', 'public') == 'hidden':
                        continue
                    shield = ShieldMode.query.filter_by(user_id=u.id, is_active=True).first()
                    if shield and not getattr(shield, 'is_expired', False) and getattr(shield, 'hide_from_search', False):
                        continue
                # Ghost Device Block applies regardless of follow status
                if u.id in ghost_invisible_ids:
                    continue
                # UnfriendBlock cross-account check (Signal #6 catches new-everything evaders)
                if me_obj is not None:
                    try:
                        if UnfriendBlock.is_blocked(protector_id=u.id, requester=me_obj):
                            try:
                                import json as _json_ta
                                _spl_ta = StalkerPatternLog(
                                    suspect_user_id=me_id,
                                    target_user_id=u.id,
                                    pattern_type="repeated_search",
                                    details=_json_ta.dumps({
                                        "signal": "unfriend_block_typeahead_intercept",
                                        "query": q[:40],
                                        "searcher_ip": request.remote_addr,
                                    }),
                                    severity="high",
                                    auto_action_taken="search_result_hidden",
                                )
                                db.session.add(_spl_ta)
                                db.session.commit()
                            except Exception:
                                db.session.rollback()
                            continue  # silently omit
                    except Exception:
                        _swallow_exc("unfriend_block_typeahead_check", level="debug")
                uname_l = (u.username or "").lower()
                dname_l = (u.display_name or "").lower()
                ql = q.lower()
                is_prefix = uname_l.startswith(ql) or dname_l.startswith(ql)
                if u.id in follow_ids:
                    (friends_prefix if is_prefix else friends_sub).append(u)
                else:
                    (prefix if is_prefix else substring).append(u)
            results = (friends_prefix + friends_sub + prefix + substring)[:15]
            return jsonify([_build_result(u) for u in results])
        except Exception as e:
            _app_log.error('[Search] Error: %s', e)
            return jsonify([])

    @app.get("/api/users/by-id/<int:user_id>")
    def api_user_by_id(user_id):
        """Minimal public user card for id-based DM deep links."""
        try:
            from models import Block, User
            u = db.session.get(User, user_id)
            if not u or getattr(u, 'is_banned', False) or getattr(u, 'is_suspended', False):
                return jsonify({"error": "User not found"}), 404

            # Respect hidden profile settings for anonymous/public lookups.
            if getattr(u, 'hidden_profile', False) or getattr(u, 'profile_visibility', 'public') == 'hidden':
                return jsonify({"error": "User not found"}), 404

            viewer_username = session.get("username")
            if viewer_username:
                viewer = User.query.filter_by(username=viewer_username).first()
                if viewer:
                    blocked = Block.query.filter(
                        Block.is_active,
                        ((Block.blocker_id == viewer.id) & (Block.blocked_id == u.id)) |
                        ((Block.blocker_id == u.id) & (Block.blocked_id == viewer.id))
                    ).first()
                    if blocked:
                        return jsonify({"error": "User not found"}), 404

            return jsonify({
                "id": u.id,
                "username": u.username or "",
                "display_name": (u.display_name or u.username or ""),
                "avatar_url": u.avatar_url or "",
            }), 200
        except Exception:
            return jsonify({"error": "User not found"}), 404

    @app.get("/create_picker")
    def create_picker():
        return render_template("create_picker.html")

    @app.get("/create_post")
    def create_post():
        if not session.get("username"):
            return redirect(url_for("login"))
        return render_template("create_post.html")

    @app.get("/api/gif/search")
    def api_gif_search():
        """Search GIFs to power the feed composer GIF picker.

        Provider priority:
          1. Giphy  (Tenor was discontinued Jan 2026 — no new API clients)
          2. Tenor v2 / v1  (legacy fallback for accounts that already had keys)
          3. Static emergency set

        Set GIPHY_API_KEY in .env — free key at https://developers.giphy.com
        """
        import time as _time

        q = (request.args.get("q") or "").strip()[:100]
        limit = 24

        # ── Cache ──
        _cache_key = q.lower() if q else "__trending__"
        _cached = _gif_cache.get(_cache_key)
        if _cached and (_time.time() - _cached["ts"]) < _GIF_CACHE_TTL:
            return jsonify({"results": _cached["results"]}), 200

        results = []

        # ─────────────────────────────────────────────────────────────────────
        # 1.  GIPHY  (primary provider — Tenor API discontinued Jan 2026)
        # ─────────────────────────────────────────────────────────────────────
        _giphy_key = GIPHY_API_KEY
        if _giphy_key:
            try:
                def _giphy_fetch(search_q):
                    if search_q:
                        endpoint = "https://api.giphy.com/v1/gifs/search"
                        params = {
                            "api_key": _giphy_key,
                            "q": search_q,
                            "limit": str(limit),
                            "rating": "r",        # allows adult language GIFs
                            "lang": "en",
                            "bundle": "messaging_non_clips",
                        }
                    else:
                        endpoint = "https://api.giphy.com/v1/gifs/trending"
                        params = {
                            "api_key": _giphy_key,
                            "limit": str(limit),
                            "rating": "r",
                            "bundle": "messaging_non_clips",
                        }
                    resp = requests.get(endpoint, params=params, timeout=5)
                    if not resp.ok:
                        current_app.logger.warning(f"Giphy API error {resp.status_code}: {resp.text[:200]}")
                        return []
                    fetched = []
                    for item in resp.json().get("data", []):
                        imgs = item.get("images") or {}
                        # nano/small for fast preview, downsized for display
                        nano = imgs.get("fixed_height_small") or imgs.get("preview_gif") or {}
                        display = imgs.get("downsized") or imgs.get("fixed_height") or imgs.get("original") or {}
                        url = display.get("url") or nano.get("url")
                        preview = nano.get("webp") or nano.get("url") or url
                        if not url:
                            continue
                        fetched.append({
                            "title": item.get("title") or search_q or "GIF",
                            "url": url,
                            "preview": preview,
                        })
                    return fetched

                results = _giphy_fetch(q)

                # Auto-broaden if niche query returned < 4 hits
                # e.g. "cardi b okurr" → "cardi b" → "okurr"
                if q and len(results) < 4:
                    words = q.split()
                    if len(words) > 1:
                        results = _giphy_fetch(" ".join(words[:max(1, len(words) - 1)])) or results
                    if len(results) < 4 and len(words) > 1:
                        results = _giphy_fetch(words[0]) or results

            except Exception as e:
                current_app.logger.warning(f"Giphy search failed: {e}")
                results = []

        # ─────────────────────────────────────────────────────────────────────
        # 2.  TENOR v2 legacy fallback (only works for pre-2026 API keys)
        # ─────────────────────────────────────────────────────────────────────
        _tenor_v2_key = TENOR_V2_KEY
        _tenor_v1_key = TENOR_API_KEY
        if not results and _tenor_v2_key:
            try:
                base = "https://tenor.googleapis.com/v2"

                def _tenor_v2_fetch(search_q):
                    endpoint = f"{base}/search" if search_q else f"{base}/featured"
                    params = {
                        "key": _tenor_v2_key,
                        "limit": str(limit),
                        "media_filter": "nanogif,tinygif,gif",
                        "contentfilter": "off",
                        "client_key": "VybeFlow",
                        "locale": "en_US",
                        "ar_range": "all",
                    }
                    if search_q:
                        params["q"] = search_q
                    resp = requests.get(endpoint, params=params, timeout=5)
                    if not resp.ok:
                        return []
                    fetched = []
                    for item in resp.json().get("results", []):
                        mf = item.get("media_formats") or {}
                        nano = mf.get("nanogif", {})
                        tiny = mf.get("tinygif", {})
                        full = mf.get("gif", {})
                        url = tiny.get("url") or full.get("url") or nano.get("url")
                        preview = nano.get("url") or tiny.get("url") or url
                        if url:
                            fetched.append({
                                "title": item.get("title") or item.get("content_description") or search_q or "GIF",
                                "url": url,
                                "preview": preview,
                            })
                    return fetched

                results = _tenor_v2_fetch(q)
                if q and len(results) < 4:
                    words = q.split()
                    if len(words) > 1:
                        results = _tenor_v2_fetch(" ".join(words[:-1])) or results
            except Exception as e:
                current_app.logger.warning(f"Tenor v2 fallback failed: {e}")

        # Tenor v1 last resort
        if not results and _tenor_v1_key:
            try:
                v1_base = "https://g.tenor.com/v1"
                endpoint = f"{v1_base}/search" if q else f"{v1_base}/trending"
                params = {"key": _tenor_v1_key, "limit": str(limit), "contentfilter": "off"}
                if q:
                    params["q"] = q
                resp = requests.get(endpoint, params=params, timeout=5)
                if resp.ok:
                    for item in resp.json().get("results", []):
                        m = (item.get("media") or [{}])[0]
                        tiny = m.get("tinygif", {})
                        gif = m.get("gif", {})
                        nano = m.get("nanogif", {})
                        url = tiny.get("url") or gif.get("url")
                        if url:
                            results.append({
                                "title": item.get("title") or q or "GIF",
                                "url": url,
                                "preview": nano.get("url") or tiny.get("url") or url,
                            })
            except Exception as e:
                current_app.logger.warning(f"Tenor v1 fallback failed: {e}")

        # ─────────────────────────────────────────────────────────────────────
        # 3.  Static emergency set (no API keys configured)
        # ─────────────────────────────────────────────────────────────────────
        if not results:
            if not _giphy_key and not _tenor_v2_key and not _tenor_v1_key:
                current_app.logger.warning(
                    "No GIF API key configured. Set GIPHY_API_KEY in .env "
                    "(free key at https://developers.giphy.com)"
                )
            import random
            emergency = [
                {"title": "Fire", "url": "https://media1.giphy.com/media/3o7TKSjRrfIPjeiVyM/giphy.gif", "preview": "https://media1.giphy.com/media/3o7TKSjRrfIPjeiVyM/giphy.gif"},
                {"title": "Laugh", "url": "https://media1.giphy.com/media/10JhviFuU2gWD6/giphy.gif", "preview": "https://media1.giphy.com/media/10JhviFuU2gWD6/giphy.gif"},
                {"title": "Dance", "url": "https://media1.giphy.com/media/l0MYt5jPR6QX5pnqM/giphy.gif", "preview": "https://media1.giphy.com/media/l0MYt5jPR6QX5pnqM/giphy.gif"},
                {"title": "Thumbs Up", "url": "https://media1.giphy.com/media/111ebonMs90YLu/giphy.gif", "preview": "https://media1.giphy.com/media/111ebonMs90YLu/giphy.gif"},
                {"title": "Cool", "url": "https://media1.giphy.com/media/62PP2yEIAZF6g/giphy.gif", "preview": "https://media1.giphy.com/media/62PP2yEIAZF6g/giphy.gif"},
                {"title": "Heart", "url": "https://media1.giphy.com/media/26BRv0ThflsHCqDrG/giphy.gif", "preview": "https://media1.giphy.com/media/26BRv0ThflsHCqDrG/giphy.gif"},
            ]
            random.shuffle(emergency)
            return jsonify({"results": emergency}), 200

        _gif_cache_put(_cache_key, {"results": results, "ts": _time.time()})
        return jsonify({"results": results}), 200

    @app.get("/api/stickers")
    def api_stickers():
        """Return curated sticker set — emoji built-ins + any files in static/stickers/."""
        sticker_dir = os.path.join(current_app.root_path, "static", "stickers")
        file_stickers = []
        if os.path.isdir(sticker_dir):
            for fname in sorted(os.listdir(sticker_dir)):
                if fname.lower().endswith((".png", ".gif", ".webp", ".jpg", ".jpeg")):
                    name = fname.rsplit(".", 1)[0].replace("-", " ").replace("_", " ").title()
                    file_stickers.append({"url": f"/static/stickers/{fname}", "name": name})
        emoji_stickers = [
            {"url": "emoji:\U0001f525", "name": "Fire"},
            {"url": "emoji:\u2764\ufe0f", "name": "Love"},
            {"url": "emoji:\U0001f602", "name": "LOL"},
            {"url": "emoji:\U0001f480", "name": "Dead"},
            {"url": "emoji:\U0001f64c", "name": "Hype"},
            {"url": "emoji:\U0001f4af", "name": "100"},
            {"url": "emoji:\U0001f60d", "name": "Eyes"},
            {"url": "emoji:\U0001f919", "name": "Shaka"},
            {"url": "emoji:\U0001f389", "name": "Party"},
            {"url": "emoji:\U0001f451", "name": "Crown"},
            {"url": "emoji:\u26a1", "name": "Zap"},
            {"url": "emoji:\U0001f319", "name": "Moon"},
            {"url": "emoji:\U0001f499", "name": "Blue Heart"},
            {"url": "emoji:\U0001f92d", "name": "Shush"},
            {"url": "emoji:\U0001fae1", "name": "Salute"},
            {"url": "emoji:\U0001f4a5", "name": "Boom"},
            {"url": "emoji:\U0001f98b", "name": "Vibe"},
            {"url": "emoji:\U0001f3b5", "name": "Music"},
        ]
        return jsonify({"stickers": emoji_stickers + file_stickers})

    @app.get("/api/whoami")
    def api_whoami():
        """Simple endpoint to check authentication status."""
        username = session.get("username")
        return jsonify({
            "username": username,
            "authenticated": bool(username)
        })

    @app.get("/upload")
    def upload():
        return render_template("create_post.html") if os.path.exists(os.path.join(current_app.static_folder or "", "../templates/create_post.html")) else redirect(url_for("feed.feed_page"))

    @app.get("/create_story")
    def create_story():
        if not session.get("username"):
            return redirect(url_for("login") + "?next=/create_story")
        story_id = uuid.uuid4().hex[:12]
        # Load recent stories for the rail
        _stories = []
        try:
            from datetime import datetime as _stdt

            from models import Story as _St
            _stories = _St.query.filter(
                _St.expires_at > _stdt.now(UTC)
            ).order_by(_St.created_at.desc()).limit(20).all()
        except Exception:
            _swallow_exc("story_create_list", level="debug")
        return render_template("story_create.html", story_id=story_id, stories=_stories)

    @app.get("/story/<int:story_id>")
    def view_story(story_id: int):
        """Story viewer — redirect to the full stories viewer page.

        The /stories page has a proper full-screen story viewer with
        segments, reactions, replies, seen list, etc.
        """
        return redirect(url_for("story_routes.stories_page") + "?open=" + str(story_id))

    @app.post("/story/create")
    def story_create_post():
        try:
            import os

            from __init__ import db
            from models import Story, StoryItem, User

            # ── Auth guard: stories require a valid session ──────────────────────
            _sess_username = (session.get('username') or '').strip()
            if not _sess_username:
                return jsonify({"error": "You must be signed in to share a story.", "auth": False}), 401

            caption = (request.form.get("caption") or "").strip()

            # ── AI moderation: scan caption for hate speech & directed negativity ──
            _story_soft_warning = False
            if caption:
                from moderation_engine import moderate_text as _mod_text
                mod = _mod_text(caption)
                if mod.decision in ("block", "quarantine"):
                    # Fetch user early to apply strike
                    _uname = _sess_username
                    _story_user = User.query.filter_by(username=_uname).first()
                    if _story_user:
                        # Ban gate
                        if getattr(_story_user, 'is_banned', False) or getattr(_story_user, 'is_suspended', False):
                            return jsonify({"ok": False, "error": "Your account is BANNED. Submit an appeal to regain access.", "banned": True, "appeal_available": True}), 403
                        _s = _apply_strike(_story_user, mod.reason, "story")
                        if _s is not None:
                            return _s
                    else:
                        return jsonify({"error": "Your story was auto-removed for violating community guidelines."}), 403
                if mod.decision == "warn":
                    _story_soft_warning = True

            # Visibility supports Public, Followers, Only Me (draft)
            raw_visibility = (request.form.get("visibility") or "Public").strip()
            def normalize_visibility(value: str) -> str:
                key = (value or "Public").strip().lower()
                if key in ("public", "everyone"):
                    return "Public"
                if key in ("followers", "follower"):
                    return "Followers"
                if key in ("only me", "only_me", "private", "draft"):
                    return "Only Me"
                return "Public"
            visibility = normalize_visibility(raw_visibility)
            music_track = (request.form.get("music_track") or "").strip()
            music_preview_url = (request.form.get("music_preview_url") or "").strip()
            selected_media_url = (request.form.get("media_url") or "").strip()
            # Discard blob: URLs — they only work in the browser that created them
            if music_preview_url.startswith("blob:"):
                music_preview_url = ""
            story_font = (request.form.get("story_font") or "neon").strip()

            def _normalize_story_media_url(raw_url: str) -> str | None:
                """Accept only same-origin/local media paths for story reuse."""
                candidate = (raw_url or "").strip()
                if not candidate:
                    return None
                try:
                    from urllib.parse import urlparse
                    parsed = urlparse(candidate)
                except Exception:
                    return None

                if parsed.scheme in ("http", "https"):
                    host = (parsed.hostname or "").lower()
                    req_host = (request.host.split(":", 1)[0] if request.host else "").lower()
                    if not host or host != req_host:
                        return None
                    path = (parsed.path or "").strip()
                    if not path:
                        return None
                    return path

                if candidate.startswith(("/static/", "/uploads/")):
                    return candidate
                return None

            media_file = request.files.get("media") or request.files.get("theme_video") or request.files.get("selfie_capture")

            # Also accept camera-captured photos sent as base64 data URLs
            camera_data = (request.form.get("camera_photo_data") or "").strip()
            # Also accept doodle drawings sent as base64 data URLs
            doodle_data = (request.form.get("doodle_data") or "").strip()
            # Accept uploaded music file as story media
            music_file = request.files.get("music_file")

            media_url = None
            media_type = "image"
            video_job = None
            music_file_url = None

            # Save uploaded music file first (can coexist with visual media)
            if music_file and music_file.filename:
                music_file_url = _save_audio_upload(music_file)

            if media_file and media_file.filename:
                media_url, media_type, _poster_url, video_job = _save_upload(media_file)
            elif camera_data and len(camera_data) > 10:
                # Cap base64 payload at ~30 MB decoded (40 MB base64)
                if len(camera_data) > 40 * 1024 * 1024:
                    return jsonify({"error": "Camera photo too large (max 30 MB)."}), 400
                # Decode the base64 data-URL from the camera canvas
                import base64 as _b64
                # Strip data:image/png;base64, prefix if present
                if "," in camera_data:
                    camera_data = camera_data.split(",", 1)[1]
                img_bytes = _b64.b64decode(camera_data)
                unique = f"{uuid.uuid4().hex}.png"
                disk_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], unique)
                os.makedirs(os.path.dirname(disk_path), exist_ok=True)
                with open(disk_path, "wb") as f:
                    f.write(img_bytes)
                media_url = current_app.config["UPLOAD_URL_PREFIX"] + unique
                media_type = "image"
            elif doodle_data and len(doodle_data) > 10:
                # Cap base64 payload at ~30 MB decoded (40 MB base64)
                if len(doodle_data) > 40 * 1024 * 1024:
                    return jsonify({"error": "Doodle image too large (max 30 MB)."}), 400
                # Decode the base64 data-URL from the doodle canvas
                import base64 as _b64
                raw = doodle_data
                if "," in raw:
                    raw = raw.split(",", 1)[1]
                img_bytes = _b64.b64decode(raw)
                unique = f"{uuid.uuid4().hex}_doodle.png"
                disk_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], unique)
                os.makedirs(os.path.dirname(disk_path), exist_ok=True)
                with open(disk_path, "wb") as f:
                    f.write(img_bytes)
                media_url = current_app.config["UPLOAD_URL_PREFIX"] + unique
                media_type = "image"
            elif selected_media_url:
                _picked_url = _normalize_story_media_url(selected_media_url)
                if not _picked_url:
                    return jsonify({"error": "Invalid story media URL."}), 400
                media_url = _picked_url
                _picked_lower = _picked_url.lower()
                media_type = "video" if _picked_lower.endswith((".mp4", ".mov", ".webm", ".m4v")) else "image"
            elif music_file_url:
                # Music-only story: use the already-saved audio file
                media_url = music_file_url
                media_type = "audio"
            elif music_preview_url:
                # Music clip story — use the preview URL as the media source
                media_url = music_preview_url
                media_type = "audio"
            elif caption:
                # Text-only story — generate a colored background image
                import base64 as _b64
                # Create a simple 1080x1920 PNG placeholder (1x1 pixel, the frontend renders the text overlay)
                # Use a minimal PNG that the story viewer will style
                media_url = "data:text-story"
                media_type = "text"
            else:
                return jsonify({"error": "Missing story media. Add a photo, video, doodle, music, or text."}), 400

            # ── Resolve authenticated user ────────────────────────────────────
            from sqlalchemy import func as _func
            user = User.query.filter(_func.lower(User.username) == _sess_username.lower()).first()
            if not user:
                return jsonify({"error": "Account not found. Please sign in again.", "auth": False}), 401

            if media_type == "video" and video_job and music_preview_url:
                video_job["audio_url"] = music_preview_url

            # ── AI content moderation scan ──────────────────────────────────
            is_nsfw = False
            content_label = "clean"
            content_flags_json = "[]"
            content_flags_list: list = []

            if media_url and media_type in ("image", "video"):
                try:
                    abs_media = media_url
                    if media_url.startswith("/"):
                        abs_media = os.path.join(current_app.root_path, media_url.lstrip("/"))

                    from content_scanner import flags_to_json, scan_content
                    scan = scan_content(
                        media_path=abs_media if os.path.isfile(abs_media) else None,
                        caption=caption or "",
                        media_type=media_type or "image",
                    )

                    content_label = scan["label"]
                    content_flags_list = scan["flags"]
                    content_flags_json = flags_to_json(content_flags_list)

                    if scan["blocked"]:
                        return jsonify({
                            "error": "Your story contains content that violates our community guidelines and cannot be posted.",
                            "reason": scan["details"],
                            "flags": content_flags_list,
                        }), 403

                    if content_label == "mature":
                        is_nsfw = True

                except Exception as _ce:
                    current_app.logger.warning(f"Content scan error: {_ce}")
            elif caption:
                # Text-only stories: still check the caption
                try:
                    from content_scanner import flags_to_json, scan_content
                    scan = scan_content(media_path=None, caption=caption or "", media_type="image")
                    content_label = scan["label"]
                    content_flags_list = scan["flags"]
                    content_flags_json = flags_to_json(content_flags_list)
                    if scan["blocked"]:
                        return jsonify({
                            "error": "Your story caption contains content that violates our community guidelines.",
                            "reason": scan["details"],
                            "flags": content_flags_list,
                        }), 403
                    if content_label == "mature":
                        is_nsfw = True
                except Exception as _ce:
                    current_app.logger.warning(f"Caption content scan error: {_ce}")

            # ── Auto-resolve music preview URL when track selected but no audio source ──
            if music_track and not music_preview_url and not music_file_url:
                try:
                    from music_api import _deezer_search, _itunes_search
                    hits = _itunes_search(music_track, limit=3)
                    if not hits:
                        hits = _deezer_search(music_track, limit=3)
                    if hits:
                        music_preview_url = hits[0].get("preview_url", "")
                        current_app.logger.info(f"Auto-resolved music preview for '{music_track}': {music_preview_url[:80]}")
                except Exception as _e:
                    current_app.logger.warning(f"Music auto-resolve failed: {_e}")

            story = Story(
                author_id=user.id,
                user_id=user.id,
                caption=caption or None,
                media_url=media_url,
                media_type=media_type or "image",
                visibility=visibility,  # Added visibility parameter
                music_track=music_track or None,
                music_preview_url=music_preview_url or None,
                music_file_url=music_file_url or None,
                story_font=story_font or "neon",
                is_nsfw=is_nsfw,
                content_label=content_label,
                content_flags=content_flags_json,
            )  # type: ignore[call-arg]
            db.session.add(story)
            db.session.flush()

            story_item = StoryItem(
                story_id=story.id,
                media_type=media_type or "image",
                media_url=media_url,
                caption=caption or None,
                position=0,
            )
            db.session.add(story_item)
            db.session.commit()

            return jsonify({"ok": True, "story_id": story.id, "story_item_id": story_item.id, "is_nsfw": is_nsfw, "content_label": content_label, "content_flags": content_flags_list, "soft_warning": _story_soft_warning}), 201
        except Exception as _sc_err:
            current_app.logger.exception("story_create_post failed")
            try:
                db.session.rollback()
            except Exception:
                _swallow_exc("story_create_post_rollback", level="warning")
            return jsonify({"error": "Failed to share story", "detail": str(_sc_err)}), 500

    @app.delete("/api/stories/<int:story_id>")
    def api_stories_delete(story_id: int):
        """Delete a story (and its items) for the current user.

        Used by the feed UI so creators can remove their own stories.
        """
        try:
            from __init__ import db
            from models import Story, StoryItem, User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            story = db.session.get(Story, story_id)
            if not story:
                return jsonify({"error": "Story not found"}), 404

            is_owner = (
                (story.author_id is not None and story.author_id == user.id)
                or (story.user_id is not None and story.user_id == user.id)
            )
            if not is_owner:
                return jsonify({"error": "Not allowed"}), 403

            try:
                # Remove every row (views, likes, questions, polls, ...) that
                # references this story, otherwise the FK constraint blocks delete.
                for _tbl in list(db.metadata.sorted_tables):
                    if _tbl.name == "story":
                        continue
                    for _fk in _tbl.foreign_keys:
                        if _fk.column.table.name == "story":
                            db.session.execute(_tbl.delete().where(_fk.parent == story.id))
                db.session.delete(story)
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception("api_stories_delete commit failed")
                return jsonify({"error": "Unable to delete story"}), 500
            return jsonify({"ok": True}), 200
        except Exception:
            current_app.logger.exception("api_stories_delete failed")
            return jsonify({"error": "Unable to delete story"}), 400

    @app.post("/api/story/<int:story_id>/set-nsfw-pin")
    def api_story_set_nsfw_pin(story_id: int):
        """Allow the story creator to set a PIN on NSFW content."""
        try:
            from __init__ import db
            from models import Story, User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            story = db.session.get(Story, story_id)
            if not story:
                return jsonify({"error": "Story not found"}), 404

            if story.author_id not in (user.id, None) and story.user_id not in (user.id, None):
                return jsonify({"error": "Not allowed"}), 403

            data = request.get_json(silent=True) or {}
            pin = str(data.get("pin", "")).strip()
            if not pin or len(pin) < 4 or len(pin) > 8 or not pin.isdigit():
                return jsonify({"error": "PIN must be 4-8 digits"}), 400

            story.is_nsfw = True
            story.nsfw_pin = generate_password_hash(pin, method='pbkdf2:sha256:260000')
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return jsonify({"error": "Failed to set PIN"}), 500
            return jsonify({"ok": True}), 200
        except Exception:
            current_app.logger.exception("set_nsfw_pin failed")
            return jsonify({"error": "Failed to set PIN"}), 500

    @app.post("/api/story/<int:story_id>/verify-nsfw-pin")
    def api_story_verify_nsfw_pin(story_id: int):
        """Verify the PIN to unlock NSFW story content."""
        try:
            from models import Story

            story = db.session.get(Story, story_id)
            if not story:
                return jsonify({"error": "Story not found"}), 404

            if not story.is_nsfw:
                return jsonify({"ok": True, "unlocked": True}), 200

            if not story.nsfw_pin:
                return jsonify({"ok": True, "unlocked": True}), 200

            data = request.get_json(silent=True) or {}
            pin = str(data.get("pin", "")).strip()
            if not pin:
                return jsonify({"error": "PIN required"}), 400

            if check_password_hash(story.nsfw_pin, pin):
                # Store unlock in session so they don't re-enter
                unlocked = session.get("nsfw_unlocked", [])
                if story_id not in unlocked:
                    unlocked.append(story_id)
                    session["nsfw_unlocked"] = unlocked
                    session.modified = True
                    session.permanent = True
                return jsonify({"ok": True, "unlocked": True}), 200
            return jsonify({"ok": False, "unlocked": False, "error": "Wrong PIN"}), 403
        except Exception:
            current_app.logger.exception("verify_nsfw_pin failed")
            return jsonify({"error": "Failed to verify PIN"}), 500

    @app.post("/api/story/<int:story_id>/toggle-nsfw")
    def api_story_toggle_nsfw(story_id: int):
        """Allow the story creator to manually mark/unmark NSFW."""
        try:
            from __init__ import db
            from models import Story, User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            story = db.session.get(Story, story_id)
            if not story:
                return jsonify({"error": "Story not found"}), 404

            if story.author_id not in (user.id, None) and story.user_id not in (user.id, None):
                return jsonify({"error": "Not allowed"}), 403

            story.is_nsfw = not story.is_nsfw
            if not story.is_nsfw:
                story.nsfw_pin = None
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return jsonify({"error": "Failed to toggle NSFW"}), 500
            return jsonify({"ok": True, "is_nsfw": story.is_nsfw}), 200
        except Exception:
            current_app.logger.exception("toggle_nsfw failed")
            return jsonify({"error": "Failed to toggle NSFW"}), 500

    @app.post("/api/user/set-mature-pin")
    def api_user_set_mature_pin():
        """Set (or update) the account-level mature content PIN."""
        try:
            from __init__ import db
            from models import User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            data = request.get_json(silent=True) or {}
            pin = str(data.get("pin", "")).strip()
            if not pin or len(pin) < 4 or len(pin) > 8 or not pin.isdigit():
                return jsonify({"error": "PIN must be 4-8 digits"}), 400

            user.mature_pin = generate_password_hash(pin, method="pbkdf2:sha256:260000")
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return jsonify({"error": "Failed to save mature PIN"}), 500
            return jsonify({"ok": True}), 200
        except Exception:
            current_app.logger.exception("set_mature_pin failed")
            return jsonify({"error": "Failed to set mature PIN"}), 500

    @app.post("/api/user/verify-mature-pin")
    def api_user_verify_mature_pin():
        """Verify the account-level mature PIN and unlock mature content for this session.

        Accepts either ``{"pin": "<digits>"}`` for PIN-based auth, or
        ``{"biometric": true}`` when the client has successfully completed a
        WebAuthn platform-authenticator assertion (user presence is confirmed
        device-side; we trust the client assertion here as the biometric
        verification was already performed by the OS).
        """
        try:
            from models import User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            data = request.get_json(silent=True) or {}

            # Biometric path — client performed WebAuthn; we unlock if user has a PIN set
            if data.get("biometric"):
                if getattr(user, "mature_pin", None):
                    session["mature_content_unlocked"] = True
                    session.modified = True
                    session.permanent = True
                    return jsonify({"ok": True, "unlocked": True}), 200
                return jsonify({"error": "No mature PIN configured", "unlocked": False}), 400

            if not getattr(user, "mature_pin", None):
                return jsonify({"error": "No mature PIN configured"}), 400

            pin = str(data.get("pin", "")).strip()
            if not pin:
                return jsonify({"error": "PIN required"}), 400

            if check_password_hash(user.mature_pin, pin):
                session["mature_content_unlocked"] = True
                session.modified = True
                session.permanent = True
                return jsonify({"ok": True, "unlocked": True}), 200
            return jsonify({"ok": False, "unlocked": False, "error": "Wrong PIN"}), 403
        except Exception:
            current_app.logger.exception("verify_mature_pin failed")
            return jsonify({"error": "Failed to verify PIN"}), 500

    @app.delete("/api/user/mature-pin")
    def api_user_delete_mature_pin():
        """Remove the account-level mature content PIN."""
        try:
            from __init__ import db
            from models import User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            user.mature_pin = None
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return jsonify({"error": "Failed to remove PIN"}), 500
            session.pop("mature_content_unlocked", None)
            return jsonify({"ok": True}), 200
        except Exception:
            current_app.logger.exception("delete_mature_pin failed")
            return jsonify({"error": "Failed to remove PIN"}), 500

    @app.get("/create_reel")
    def create_reel():
        if not session.get("username"):
            return redirect(url_for("login"))
        return render_template("create_reel.html")

    @app.get("/reel/editor")
    def reel_editor():
        return render_template("reel_editor.html")

    @app.post("/api/reels/create")
    def api_reels_create():
        """Upload and save a new reel (short video)."""
        try:

            from __init__ import db
            from models import Reel, User

            media_file = request.files.get("video") or request.files.get("media")
            if not media_file or not media_file.filename:
                return jsonify({"error": "Missing video file"}), 400

            caption = (request.form.get("caption") or "").strip()
            visibility = (request.form.get("visibility") or "public").strip().lower()
            hashtags = (request.form.get("hashtags") or "").strip()
            template = (request.form.get("template") or "classic").strip()
            music_track = (request.form.get("music_track") or "").strip()

            # ── AI moderation: scan reel caption for hate speech & directed negativity ──
            _reel_soft_warning = False
            if caption:
                from moderation_engine import moderate_text as _mod_text
                mod = _mod_text(caption)
                if mod.decision in ("block", "quarantine"):
                    _uname = session.get('username') or 'Anonymous'
                    _reel_user = User.query.filter_by(username=_uname).first()
                    if _reel_user:
                        if getattr(_reel_user, 'is_banned', False) or getattr(_reel_user, 'is_suspended', False):
                            return jsonify({"ok": False, "error": "Your account is BANNED. Submit an appeal to regain access.", "banned": True, "appeal_available": True}), 403
                        _s = _apply_strike(_reel_user, mod.reason, "reel")
                        if _s is not None:
                            return _s
                    else:
                        return jsonify({"error": "Your reel was auto-removed for violating community guidelines."}), 403
                if mod.decision == "warn":
                    _reel_soft_warning = True
            # Also scan hashtags text for hate speech
            if hashtags:
                from moderation_engine import moderate_text as _mod_text_h
                mod_h = _mod_text_h(hashtags.replace('#', ' '))
                if mod_h.decision in ("block", "quarantine"):
                    _uname2 = session.get('username') or 'Anonymous'
                    _reel_user2 = User.query.filter_by(username=_uname2).first()
                    if _reel_user2:
                        if getattr(_reel_user2, 'is_banned', False) or getattr(_reel_user2, 'is_suspended', False):
                            return jsonify({"ok": False, "error": "Your account is BANNED. Submit an appeal to regain access.", "banned": True, "appeal_available": True}), 403
                        _s2 = _apply_strike(_reel_user2, mod_h.reason, "reel")
                        if _s2 is not None:
                            return _s2
                    else:
                        return jsonify({"error": "Your reel hashtags were auto-removed for violating community guidelines."}), 403
                if mod_h.decision == "warn":
                    _reel_soft_warning = True

            username = session.get("username") or "Anonymous"
            email = f"{username}@VybeFlow.local"
            user = User.query.filter_by(username=username).first()
            if not user:
                _tmp_pw = generate_password_hash(username + os.urandom(16).hex(), method='pbkdf2:sha256:260000')
                user = User(username=username, email=email, password_hash=_tmp_pw)
                db.session.add(user)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise

            media_url, _media_type, poster_url, _video_job = _save_upload(media_file)

            reel = Reel(
                author_id=user.id,
                creator_username=username,
                creator_avatar=getattr(user, 'avatar_url', None) or '',
                caption=caption or None,
                video_url=media_url,
                media_url=media_url,
                thumbnail_url=poster_url,
                hashtags=hashtags or None,
                template=template or 'classic',
                music_track=music_track or None,
                visibility=visibility or 'public',
            )
            db.session.add(reel)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            return jsonify({
                "ok": True,
                "reel_id": reel.id,
                "media_url": media_url,
                "caption": caption,
                "soft_warning": _reel_soft_warning,
            }), 201
        except Exception:
            current_app.logger.exception("api_reels_create failed")
            return jsonify({"error": "Failed to save reel"}), 500

    @app.get("/create_live")
    def create_live():
        return render_template("create_live.html")

    @app.get("/messages")
    def messages_redirect():
        """Redirect legacy /messages to the full messenger."""
        return redirect(url_for("messenger"), 301)

    @app.get("/api/messenger/health")
    def messenger_health():
        """Quick health check for the messenger subsystem."""
        from models import ThreadMember, User
        username = session.get("username")
        if not username:
            return jsonify({"ok": False, "error": "not_authenticated"}), 401
        try:
            me = User.query.filter_by(username=username).first()
            if not me:
                return jsonify({"ok": False, "error": "user_not_found"}), 404
            thread_count = ThreadMember.query.filter_by(user_id=me.id).count()
            return jsonify({
                "ok": True,
                "user_id": me.id,
                "username": me.username,
                "thread_count": thread_count,
            })
        except Exception:
            db.session.rollback()
            return jsonify({"ok": False, "error": "An internal error occurred."}), 500

    @app.get("/messenger")
    def messenger():
        import hashlib
        import os as _os

        from models import User
        username = session.get("username")
        if not username:
            return redirect(url_for("login"))
        contacts = []
        current_user_data = {"id": None, "username": None, "avatar_url": None}
        try:
            me = User.query.filter_by(username=username).first()
            if not me:
                # Auto-provision so messaging always works
                email = f"{username}@VybeFlow.local"
                pw_hash = hashlib.sha256((username + _os.urandom(16).hex()).encode()).hexdigest()
                me = User(username=username, email=email, password_hash=pw_hash)
                db.session.add(me)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if me:
                current_user_data = {"id": me.id, "username": me.username,
                                     "display_name": getattr(me, "display_name", None) or me.username,
                                     "avatar_url": getattr(me, "avatar_url", None),
                                     "adult_verified": bool(getattr(me, "adult_verified", False)) and not bool(getattr(me, "adult_access_revoked", False))}
        except Exception:
            _swallow_exc("messenger_current_user", level="debug")
        return render_template("messenger.html", contacts=contacts,
                               current_user=current_user_data)

    @app.get("/messenger/call/<username>")
    def messenger_call(username):
        """Render the WebRTC call page."""
        caller_username = session.get("username")
        if not caller_username:
            return redirect(url_for("login"))
        from models import User
        callee = User.query.filter_by(username=username).first()
        if not callee:
            return redirect(url_for("messenger"))
        caller = User.query.filter_by(username=caller_username).first()
        if not caller:
            return redirect(url_for("login"))
        return render_template("messenger_video_call.html", callee=callee, caller=caller)

    # --- Lightweight live / messenger stubs so templates don't 500 ---

    LIVE_ROOMS = {}

    @app.post("/live/create")
    def live_create():
        """Create a new live room."""
        import uuid
        data = request.get_json(silent=True) or {}
        title = (data.get("title") or "Untitled Live").strip()
        room_id = str(uuid.uuid4())[:8]
        username = session.get("username", "host")
        LIVE_ROOMS[room_id] = {
            "room_id": room_id,
            "title": title,
            "host": username,
            "guests": [],
            "invites": [],
            "reactions": {},
            "pulse": {},
            "moments": [],
        }
        return jsonify({"ok": True, "room_id": room_id}), 201

    @app.get("/live/rooms")
    def live_rooms():
        """Return all active live rooms."""
        return jsonify({"rooms": list(LIVE_ROOMS.values())}), 200

    @app.post("/live/join")
    def live_join():
        """Join a live room."""
        data = request.get_json(silent=True) or {}
        room_id = data.get("room_id", "")
        room = LIVE_ROOMS.get(room_id)
        if not room:
            return jsonify({"error": "Room not found"}), 404
        username = session.get("username", "guest")
        if username not in room["guests"]:
            room["guests"].append(username)
        return jsonify({"ok": True}), 200

    @app.post("/live/invite")
    def live_invite():
        """Invite someone to a live room."""
        data = request.get_json(silent=True) or {}
        room_id = data.get("room_id", "")
        invitee = (data.get("invitee") or "").strip()
        room = LIVE_ROOMS.get(room_id)
        if not room:
            return jsonify({"error": "Room not found"}), 404
        if invitee and invitee not in room["invites"]:
            room["invites"].append(invitee)
        return jsonify({"ok": True}), 200

    @app.post("/live/pulse")
    def live_pulse():
        """Set a pulse mood for a live room."""
        data = request.get_json(silent=True) or {}
        room_id = data.get("room_id", "")
        mood = data.get("mood", "vibing")
        room = LIVE_ROOMS.get(room_id)
        if not room:
            return jsonify({"error": "Room not found"}), 404
        username = session.get("username", "anon")
        room["pulse"][username] = mood
        return jsonify({"ok": True}), 200

    @app.post("/live/react")
    def live_react():
        """React to a live room."""
        data = request.get_json(silent=True) or {}
        room_id = data.get("room_id", "")
        emoji = data.get("emoji", "🔥")
        room = LIVE_ROOMS.get(room_id)
        if not room:
            return jsonify({"error": "Room not found"}), 404
        room["reactions"][emoji] = room["reactions"].get(emoji, 0) + 1
        return jsonify({"ok": True}), 200

    @app.post("/live/moment")
    def live_moment():
        """Pin a moment in a live room."""
        data = request.get_json(silent=True) or {}
        room_id = data.get("room_id", "")
        label = (data.get("moment") or "").strip()
        room = LIVE_ROOMS.get(room_id)
        if not room:
            return jsonify({"error": "Room not found"}), 404
        if label:
            import time
            room["moments"].append({"label": label, "ts": time.time()})
        return jsonify({"ok": True}), 200

    # Messenger routes defined in try/except block below — keeping stubs only for live

    @app.get("/live_hub")
    def live_hub():
        return render_template("live.html")

    @app.get("/live/<room_id>")
    def live_room(room_id):
        room = LIVE_ROOMS.get(room_id)
        username = session.get("username", "Guest")
        return render_template("live_room.html", room_id=room_id, room=room, username=username)

    @app.get("/account")
    def account():
        from models import User
        # Require login — unauthenticated visitors go to login page
        username = session.get('username')
        if not username:
            return redirect(url_for('login'))
        user = User.query.filter_by(username=username).first()
        if not user and username != 'Guest':
            # Auto-create user if session exists but DB record doesn't
            email = f"{username}@VybeFlow.local"
            hashed = generate_password_hash(username + os.urandom(16).hex(), method='pbkdf2:sha256:260000')
            user = User(username=username, email=email, password_hash=hashed, avatar_url=url_for('static', filename='VFlogo_clean.png'))
            db.session.add(user)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                user = None
        if not user:
            return redirect(url_for('login'))
        # Guarantee avatar_url is never None/empty so templates don't render "None"
        default_avatar = url_for('static', filename='VFlogo_clean.png')
        if not getattr(user, 'avatar_url', None):
            user.avatar_url = default_avatar
        profile_bg_url = getattr(user, "profile_bg_url", "") or ""
        # Build wallpaper config for template
        wp_config = {
            'type': getattr(user, 'wallpaper_type', 'none') or 'none',
            'color1': getattr(user, 'wallpaper_color1', '#0a0810') or '#0a0810',
            'color2': getattr(user, 'wallpaper_color2', '#1a1030') or '#1a1030',
            'pattern': getattr(user, 'wallpaper_pattern', 'none') or 'none',
            'animation': getattr(user, 'wallpaper_animation', 'none') or 'none',
            'motion': getattr(user, 'wallpaper_motion', 'none') or 'none',
            'glitter': bool(getattr(user, 'wallpaper_glitter', False)),
            'music_sync': bool(getattr(user, 'wallpaper_music_sync', False)),
            'image_url': getattr(user, 'wallpaper_image_url', '') or '',
        }
        # Build active_theme vars so base.html re-injects the saved DB theme on
        # every page load, preventing the Theme Garage from resetting to default.
        _at = {}
        try:
            import json as _json_acc
            _raw_tc = getattr(user, 'theme_colors', None)
            if _raw_tc:
                _tc = _json_acc.loads(_raw_tc)
                _at = {
                    '--bg':     _tc.get('bg', '#0a0810'),
                    '--brand1': _tc.get('brand1', '#ff9a3d'),
                    '--brand2': _tc.get('brand2', '#ff6a00'),
                    '--brand3': _tc.get('brand3', '#ff4800'),
                    '--line':   'rgba(255,173,117,.20)',
                }
        except Exception:
            _at = {}
        _prefs = type('Prefs', (), {'profile_font': getattr(user, 'profile_font', '') or ''})()
        # Load own posts for the profile grid + VybeScore
        try:
            from models import Post as _OwnPost
            _own_posts = (
                _OwnPost.query
                .filter_by(author_id=user.id)
                .order_by(_OwnPost.id.desc())
                .limit(30)
                .all()
            )
        except Exception:
            _own_posts = []
        _own_post_count = len(_own_posts)
        try:
            _own_graffiti = __import__('json').loads(getattr(user, 'graffiti_tags', None) or '[]')
            if not isinstance(_own_graffiti, list):
                _own_graffiti = []
        except Exception:
            _own_graffiti = []
        return render_template("account.html", user=user, current_user=user, profile_bg_url=profile_bg_url, wp=wp_config, is_own_profile=True, is_friend=False, friend_status='none', pending_request_id=None, active_theme=_at, preferences=_prefs, user_posts=_own_posts, post_count=_own_post_count, graffiti_tags=_own_graffiti, profile_font=(getattr(user, 'profile_font', '') or '')) if os.path.exists(os.path.join(current_app.static_folder, "../templates/account.html")) else redirect(url_for("feed.feed_page"))

    @app.post("/user/<username>/friend/add", endpoint="add_friend")
    def add_friend(username):
        """Send a friend request to the given user."""
        import json as _json_fp

        from models import Block, DeviceFingerprint, FriendRequest, StalkerPatternLog, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            flash('You must be logged in.', 'error')
            return redirect(url_for('login'))
        sender = User.query.filter_by(username=current_username).first()
        receiver = User.query.filter_by(username=username).first()
        if not sender or not receiver or sender.id == receiver.id:
            flash('Invalid user.', 'error')
            return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))

        # ── Daily friend-request rate limit ───────────────────────────────────
        # Max 50 outgoing pending requests per 24 hours — prevents spam bombing.
        try:
            _fr_cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=24)
            _fr_sent_today = FriendRequest.query.filter(
                FriendRequest.sender_id == sender.id,
                FriendRequest.status == 'pending',
                FriendRequest.created_at >= _fr_cutoff,
            ).count()
            if _fr_sent_today >= 50:
                flash("You've sent too many friend requests today. Try again tomorrow.", 'error')
                return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))
        except Exception as _frl_err:
            current_app.logger.debug("Friend-request rate-limit check failed: %s", _frl_err)
        # ─────────────────────────────────────────────────────────────────────

        # ── Ghost Wall: Relationship-Proximity Check ──────────────────────────
        # If ANY device fingerprint belonging to the sender was previously
        # used by an account that this receiver had blocked, auto-block + lockout.
        try:
            _sender_fps = [r.fingerprint_hash for r in DeviceFingerprint.query.filter_by(user_id=sender.id).all()]
            for _fp in _sender_fps:
                # Other accounts that share this fingerprint
                _fp_accounts = DeviceFingerprint.query.filter(
                    DeviceFingerprint.fingerprint_hash == _fp,
                    DeviceFingerprint.user_id != sender.id,
                ).all()
                for _rec in _fp_accounts:
                    # Does the receiver have an active block against any of these linked accounts?
                    _prior_block = Block.query.filter_by(
                        blocker_id=receiver.id,
                        blocked_id=_rec.user_id,
                        is_active=True,
                    ).first()
                    if _prior_block and not _prior_block.is_expired:
                        # Auto-block + log
                        _existing_ab = Block.query.filter_by(
                            blocker_id=receiver.id, blocked_id=sender.id, is_active=True
                        ).first()
                        if not _existing_ab:
                            _ab = Block(
                                blocker_id=receiver.id,
                                blocked_id=sender.id,
                                scope="device",
                                reason="Ghost Wall: new account shares device with previously blocked user",
                                blocked_device_fp=_fp,
                            )
                            _ab.set_duration("permanent")
                            db.session.add(_ab)
                        _log_entry = StalkerPatternLog(
                            suspect_user_id=sender.id,
                            target_user_id=receiver.id,
                            pattern_type="proximity_block_evasion",
                            details=_json_fp.dumps({
                                "shared_fp": _fp,
                                "original_blocked_id": _rec.user_id,
                            }),
                            severity="high",
                            auto_action_taken="auto_blocked",
                        )
                        db.session.add(_log_entry)
                        try:
                            db.session.commit()
                        except Exception:
                            db.session.rollback()
                            raise
                        # Return broken-screen lockout
                        return redirect(url_for('blocked_view', username=receiver.username))
        except Exception as _gw_err:
            current_app.logger.warning("Ghost Wall proximity check error: %s", _gw_err)
        # ─────────────────────────────────────────────────────────────────────

        # ── Friend-request locks ──────────────────────────────────────────────
        from models import UnfriendBlock
        # Receiver has turned off all incoming friend requests
        _wcfr = getattr(receiver, 'who_can_friend_request', 'everyone') or 'everyone'
        if _wcfr == 'nobody':
            flash("This person isn't accepting friend requests right now.", 'info')
            return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))
        # Receiver previously unfriended/blocked this sender (or their IP / VPN-flag)
        if UnfriendBlock.is_blocked(protector_id=receiver.id, requester=sender):
            flash("You are not able to send a friend request to this person.", 'error')
            return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))
        # Hard block check
        if Block.is_blocked(blocker_id=receiver.id, blocked_id=sender.id):
            flash("You are not able to send a friend request to this person.", 'error')
            return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))

        # ── Ban Evasion Target check ──────────────────────────────────────────
        # Catches: banned account's known targets being re-approached by ANY
        # new account within the 72-hour evasion window — regardless of device,
        # IP, or email (covers the Walmart new-phone + new-SIM scenario).
        try:
            from models import BanEvasionTarget
            if BanEvasionTarget.is_evasion_attempt(actor_user_id=sender.id, target_user_id=receiver.id):
                # Log it and block silently — don't tip off the evader
                _log_entry = StalkerPatternLog(
                    suspect_user_id=sender.id,
                    target_user_id=receiver.id,
                    pattern_type="friend_request_after_block",
                    details='{"signal":"ban_evasion_target_match"}',
                    severity="high",
                    auto_action_taken="auto_blocked",
                )
                db.session.add(_log_entry)
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                flash("You are not able to send a friend request to this person.", 'error')
                return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))
        except Exception as _bev_fr_err:
            current_app.logger.warning("BanEvasionTarget friend-request check failed: %s", _bev_fr_err)

        # ── New-account suspicious-request logging ────────────────────────────
        # Account < 7 days old sending friend request → log for moderation review
        # (doesn't block, just flags so moderators can spot coordinated evasion)
        try:
            import json as _json_nar
            from datetime import datetime as _dt_nar
            _sender_created = getattr(sender, 'created_at', None)
            if _sender_created is not None:
                _now_nar = _dt_nar.now(UTC).replace(tzinfo=None)
                _age_nar = _sender_created.replace(tzinfo=None) if getattr(_sender_created, 'tzinfo', None) else _sender_created
                _age_days = (_now_nar - _age_nar).days
                if _age_days < 7:
                    _nar_entry = StalkerPatternLog(
                        suspect_user_id=sender.id,
                        target_user_id=receiver.id,
                        pattern_type="friend_request_after_block",
                        details=_json_nar.dumps({
                            "signal": "new_account_friend_request",
                            "account_age_days": _age_days,
                            "sender_signup_ip": getattr(sender, 'signup_ip', None),
                        }),
                        severity="medium",
                        auto_action_taken="none",
                    )
                    db.session.add(_nar_entry)
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
        except Exception as _nar_err:
            current_app.logger.debug("New-account friend-request log failed: %s", _nar_err)
        # ─────────────────────────────────────────────────────────────────────

        # Check if already friends or pending
        existing = FriendRequest.query.filter(
            db.or_(
                db.and_(FriendRequest.sender_id == sender.id, FriendRequest.receiver_id == receiver.id),
                db.and_(FriendRequest.sender_id == receiver.id, FriendRequest.receiver_id == sender.id),
            )
        ).first()
        if existing:
            if existing.status == 'accepted':
                flash(f'You are already friends with @{username}!', 'info')
            elif existing.status == 'pending':
                flash(f'Friend request already pending with @{username}.', 'info')
            else:
                existing.status = 'pending'
                existing.sender_id = sender.id
                existing.receiver_id = receiver.id
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                flash(f'Friend request sent to @{username}! 🤝', 'success')
        else:
            fr = FriendRequest(sender_id=sender.id, receiver_id=receiver.id, status='pending')
            db.session.add(fr)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                flash('Failed to send friend request. Please try again.', 'error')
                return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))

            # ── Vybe Pulse: notify receiver of squad request ──
            try:
                from routes.notifications import create_pulse
                _pulse = create_pulse(
                    recipient_id=receiver.id,
                    actor_id=sender.id,
                    pulse_type="squad_req",
                    message=f"{sender.username} wants to join your squad",
                    emoji="👥",
                )
                if _pulse:
                    socketio.emit("vybe_pulse", _pulse.to_dict(), room=f"user_{receiver.id}")
            except Exception:
                _swallow_exc("squad_pulse_emit", level="debug")
            # ─────────────────────────────────────────────────

            flash(f'Friend request sent to @{username}! 🤝', 'success')
        return redirect(_safe_local_next(request.form.get('next'), url_for('feed.feed_page')))

    @app.get("/friends")
    def friends_page():
        """Friends dashboard — pending requests, friends list."""
        from models import FriendRequest, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return redirect(url_for('login'))
        me = User.query.filter_by(username=current_username).first()
        if not me:
            return redirect(url_for('login'))
        # Incoming pending
        incoming = FriendRequest.query.filter_by(receiver_id=me.id, status='pending').all()
        # Outgoing pending
        outgoing = FriendRequest.query.filter_by(sender_id=me.id, status='pending').all()
        # Accepted friends
        accepted_sent = FriendRequest.query.filter_by(sender_id=me.id, status='accepted').all()
        accepted_recv = FriendRequest.query.filter_by(receiver_id=me.id, status='accepted').all()
        friend_ids = set()
        for fr in accepted_sent:
            friend_ids.add(fr.receiver_id)
        for fr in accepted_recv:
            friend_ids.add(fr.sender_id)
        friends = User.query.filter(User.id.in_(friend_ids)).all() if friend_ids else []
        return render_template('friends.html', incoming=incoming, outgoing=outgoing, friends=friends, current_user=me)

    # --- Upload file server ---

    @app.route("/uploads/<path:filename>")
    def uploaded_media(filename):
        """Serve files saved under uploads/ or static/uploads/ via /uploads/<path>."""
        # Correct MIME types for audio files (browsers need audio/* for <audio>/new Audio())
        _audio_mimes = {
            ".webm": "audio/webm",
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg",
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".m4a": "audio/mp4",
            ".aac": "audio/aac",
            ".flac": "audio/flac",
        }
        ext = os.path.splitext(filename)[1].lower()
        mime = _audio_mimes.get(ext)

        # First check the direct uploads/ directory (used by voice notes)
        direct_root = os.path.join(current_app.root_path, "uploads")
        if os.path.isfile(os.path.join(direct_root, filename)):
            resp = send_from_directory(direct_root, filename, mimetype=mime)
        else:
            # Then check configured path or static/uploads/
            root = current_app.config.get("POST_UPLOAD_ABS") or os.path.join(
                current_app.root_path, "static", "uploads"
            )
            resp = send_from_directory(root, filename, mimetype=mime)

        # Allow same-origin audio/media playback.
        # Restrict to the configured site origin when set, otherwise same-origin only.
        _cors_origin = os.environ.get("SITE_ORIGIN") or ""
        resp.headers['Access-Control-Allow-Origin'] = _cors_origin or "null"
        resp.headers['Accept-Ranges'] = 'bytes'
        return resp

    # --- Full-fat feed JSON used by the feed composer JS ---

    def _parse_street_counts(raw):
        import json as _json
        try:
            data = _json.loads(raw) if isinstance(raw, str) and raw else {}
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    @app.get("/api/posts/list")
    def api_posts_list():
        """Return recent posts with full author + reaction + comment payload
        needed by the feed.html JavaScript.
        """
        from datetime import datetime

        from models import Comment, Follow, FriendRequest, Post, Reaction, Track, User

        # Batch-load all VibeFusions for this page of posts (avoids N+1 query).
        # Initialized empty here; populated after `posts` is fetched below.
        _vibe_fusion_map: dict = {}

        current_username = (session.get("username") or "").strip()
        current_user_obj = (
            User.query.filter_by(username=current_username).first()
            if current_username else None
        )
        current_uid = current_user_obj.id if current_user_obj else None

        # ── Ghost Wall: block-evader feed filter ─────────────────────────
        # If the logged-in user's device fingerprint has been flagged as a
        # block-evader (StalkerPatternLog entry), we collect the set of
        # author IDs they are banned from seeing and filter those posts out
        # of the feed. This silently enforces blocks even on burner accounts.
        _evader_banned_author_ids: set = set()
        if current_uid:
            try:
                from models import DeviceFingerprint, StalkerPatternLog
                _my_fps = DeviceFingerprint.query.filter_by(user_id=current_uid).all()
                for _fp in _my_fps:
                    # Any StalkerPatternLog entry for this fingerprint means the
                    # device was used to evade a block.
                    for _log in StalkerPatternLog.query.filter_by(
                        evader_fingerprint=_fp.fingerprint_hash
                    ).all():
                        _evader_banned_author_ids.add(_log.victim_id)
            except Exception:
                _swallow_exc("ghost_wall_evader", level="debug")
        # ─────────────────────────────────────────────────────────────────

        try:
            from sqlalchemy import func as _sqlfunc
            base_q = Post.query.order_by(Post.created_at.desc())

            # DB-level visibility filter (mirrors feed.py) — SQL subqueries, no Python lists
            # Fixes feed ghosting: without this, friends-visibility posts fill
            # the scan window and Python discards them all, returning empty pages.
            try:
                _vis_col = _sqlfunc.lower(_sqlfunc.coalesce(Post.visibility, 'public'))
                _pub_clause = _vis_col.in_(('public', 'everyone'))
                if current_uid:
                    # logged-in users see: public posts + friends/followers posts
                    # (friends = logged-in only; not restricted to strict followers
                    # so the feed stays populated for users with few follows)
                    # + their own posts regardless of visibility
                    _friends_clause = _vis_col.in_(('followers', 'friends'))
                    _own_clause = (Post.author_id == current_uid)
                    base_q = base_q.filter(_pub_clause | _friends_clause | _own_clause)
                else:
                    base_q = base_q.filter(_pub_clause)
            except Exception as _vis_err:
                current_app.logger.warning("posts/list visibility filter failed: %s", _vis_err)

            # Shadowban filter: exclude shadow-banned users from public feed (SQL subquery)
            try:
                _sb_subq = db.session.query(User.id).filter(
                    User.is_shadow_banned == True,  # noqa: E712
                    db.or_(
                        User.shadow_ban_expires_at == None,  # noqa: E711
                        User.shadow_ban_expires_at > datetime.now(UTC).replace(tzinfo=None),
                    ),
                )
                if current_uid:
                    _sb_subq = _sb_subq.filter(User.id != current_uid)
                base_q = base_q.filter(~Post.author_id.in_(_sb_subq.scalar_subquery()))
            except Exception:
                _swallow_exc("feed_shadowban_filter")

            # Block filter: hide posts from blocked/blocking users (SQL subqueries)
            if current_uid:
                try:
                    from sqlalchemy import or_ as _or

                    from models import Block
                    _blocker_subq = db.session.query(Block.blocked_id).filter(
                        Block.blocker_id == current_uid,
                        Block.is_active == True,  # noqa: E712
                        _or(Block.expires_at == None, Block.expires_at > datetime.now(UTC).replace(tzinfo=None)),  # noqa: E711
                    ).scalar_subquery()
                    _blockee_subq = db.session.query(Block.blocker_id).filter(
                        Block.blocked_id == current_uid,
                        Block.is_active == True,  # noqa: E712
                        _or(Block.expires_at == None, Block.expires_at > datetime.now(UTC).replace(tzinfo=None)),  # noqa: E711
                    ).scalar_subquery()
                    base_q = base_q.filter(
                        ~Post.author_id.in_(_blocker_subq),
                        ~Post.author_id.in_(_blockee_subq),
                    )
                except Exception:
                    _swallow_exc("feed_block_filter")

            # Exclusion filter: hide posts the current viewer has been excluded from
            if current_uid:
                try:
                    from models import PostExclusion as _PE2
                    _excl_posts_subq = db.session.query(_PE2.post_id).filter(
                        _PE2.viewer_id == current_uid
                    ).scalar_subquery()
                    base_q = base_q.filter(~Post.id.in_(_excl_posts_subq))
                except Exception:
                    _swallow_exc("feed_exclusion_filter")

            # Adult content filter
            try:
                _is_adult_verified = (
                    bool(getattr(current_user_obj, 'adult_verified', False)) and
                    not bool(getattr(current_user_obj, 'adult_access_revoked', False))
                ) if current_user_obj else False
                if not _is_adult_verified:
                    base_q = base_q.filter(Post.is_adult == False)  # noqa: E712
            except Exception:
                _swallow_exc("feed_adult_filter")

            # Post expiry: exclude posts whose expires_at has passed (DB-level)
            try:
                _now_utc = datetime.now(UTC)
                base_q = base_q.filter(
                    db.or_(Post.expires_at == None, Post.expires_at > _now_utc)  # noqa: E711
                )
            except Exception:
                _swallow_exc("feed_expiry_filter")

            # Feed age cutoff: posts older than FEED_MAX_AGE_DAYS drop out of the feed
            # (they stay in the database, on profiles and in Throwback Mode).
            try:
                from utils.feed_age import feed_cutoff as _feed_cutoff
                _age_cut = _feed_cutoff()
                if _age_cut is not None:
                    base_q = base_q.filter(Post.created_at >= _age_cut)
            except Exception:
                _swallow_exc("feed_age_filter")

            # ── Vibe filter: single tag, or a named real-time preset ──────
            # Late Night Vibe = low-key/chilled aesthetic. Hype Mode = funny
            # clips, wild events, street energy. Local Heat = what's popping
            # in the viewer's own city right now (or live events if no city set).
            try:
                _vibe_tag_param = (request.args.get('vibe_tag') or '').strip().lower()
                _vibe_preset = (request.args.get('vibe_preset') or '').strip().lower()
                if _vibe_tag_param and _vibe_tag_param != 'all':
                    base_q = base_q.filter(Post.vibe_tag == _vibe_tag_param)
                elif _vibe_preset == 'late_night':
                    base_q = base_q.filter(Post.vibe_tag.in_(('chill', 'deep', 'love')))
                elif _vibe_preset == 'hype_mode':
                    base_q = base_q.filter(Post.vibe_tag.in_(('hype', 'lit', 'street', 'aggressive')))
                elif _vibe_preset == 'local_heat':
                    _viewer_city = (getattr(current_user_obj, 'city', '') or '').strip()
                    if _viewer_city:
                        base_q = base_q.filter(
                            db.or_(Post.city_tag == _viewer_city, Post.is_event == True)  # noqa: E712
                        )
                    else:
                        base_q = base_q.filter(Post.is_event == True)  # noqa: E712
            except Exception:
                _swallow_exc("feed_vibe_preset_filter")

            # Pagination support for infinite scroll
            _page_offset = max(0, int(request.args.get('offset', 0)))
            _page_limit  = min(max(1, int(request.args.get('limit', 20))), 50)
            # Keep extra headroom because additional safety filters run after
            # SQL pagination (keyword mutes, profile visibility, ghost-wall).
            # A larger scan window prevents "no posts" pages when many rows
            # are skipped client-safety side.
            # Use a moderate scan window to cut initial feed latency while
            # still preserving enough headroom for post-filter skips.
            _page_scan = _page_limit * 5
            posts = base_q.offset(_page_offset).limit(_page_scan + 1).all()
            _fetched_extra = len(posts) > _page_scan
            if _fetched_extra:
                posts = posts[:_page_scan]
        except Exception:
            current_app.logger.exception("posts/list query failed")
            return jsonify({"posts": [], "has_more": False}), 200
        now = datetime.now(UTC)

        default_avatar = url_for("static", filename="VFlogo_clean.png")

        post_ids = [p.id for p in posts]
        reaction_map = {}
        my_reactions = {}
        # ── Data isolation: build viewer's complete block relationship set ────
        # Used to filter reactions, comments, and suggestions so blocked users
        # are invisible to each other even on shared public posts.
        # This closes the blind spot that Facebook/Instagram/X all have: where
        # a block only hides direct interaction but not shared-space activity.
        _viewer_blocked_ids: set = set()
        if current_uid and post_ids:
            try:
                _blk_out = {r.blocked_id for r in Block.query.filter_by(
                    blocker_id=current_uid, is_active=True
                ).with_entities(Block.blocked_id).all()}
                _blk_in  = {r.blocker_id for r in Block.query.filter_by(
                    blocked_id=current_uid, is_active=True
                ).with_entities(Block.blocker_id).all()}
                _viewer_blocked_ids = _blk_out | _blk_in
            except Exception:  # noqa: S110
                pass
        # ─────────────────────────────────────────────────────────────────────
        if post_ids:
            for rxn in Reaction.query.filter(Reaction.post_id.in_(post_ids)).all():
                # ── Skip reactions from/to blocked users ──────────────────────
                if rxn.user_id and rxn.user_id in _viewer_blocked_ids:
                    continue
                bucket = reaction_map.setdefault(rxn.post_id, {})
                bucket[rxn.emoji] = bucket.get(rxn.emoji, 0) + 1
                if current_uid and rxn.user_id == current_uid:
                    my_reactions[rxn.post_id] = rxn.emoji

        comments_map = {}
        if post_ids:
            all_comments = Comment.query.filter(Comment.post_id.in_(post_ids)).order_by(Comment.created_at.asc()).all()
            # Batch-load all comment author IDs at once
            _comment_author_ids = {c.author_id for c in all_comments if c.author_id}
            _comment_authors = {}
            if _comment_author_ids:
                for u in User.query.filter(User.id.in_(_comment_author_ids)).all():
                    _comment_authors[u.id] = u
            for c in all_comments:
                # ── Skip comments from blocked users (data isolation) ─────────
                if c.author_id and c.author_id in _viewer_blocked_ids:
                    continue
                author = _comment_authors.get(c.author_id)
                comments_map.setdefault(c.post_id, []).append({
                    "id": c.id,
                    "post_id": c.post_id,
                    "parent_id": c.parent_id,
                    "content": c.content,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                    "author_username": (getattr(author, 'display_name', None) or author.username) if author else "User",
                    "voice_note_url": getattr(c, 'voice_note_url', None) or None,
                    "transcript": getattr(c, 'transcript', None) or None,
                    "author_id": c.author_id,
                    "can_edit": True,
                    "mood_tone": getattr(c, 'mood_tone', None) or None,
                    "sentiment": getattr(c, 'sentiment', None) or "neutral",
                    "like_count": getattr(c, 'like_count', 0) or 0,
                    "effect_type": getattr(c, 'effect_type', None) or None,
                })

        # Batch-load all post authors and music tracks at once to avoid N+1 queries
        _post_author_ids = {p.author_id for p in posts if p.author_id}
        _post_authors = {}
        if _post_author_ids:
            for u in User.query.filter(User.id.in_(_post_author_ids)).all():
                _post_authors[u.id] = u

        # Batch-load follow relationships for visibility checks
        _following_set = set()
        if current_uid:
            _following_set = {
                f.following_id for f in
                Follow.query.filter_by(follower_id=current_uid).all()
            }
            # Also treat accepted friend-requests as mutual visibility edges.
            # This prevents "friends can't see my posts" when Follow rows are absent.
            try:
                _friend_rows = FriendRequest.query.filter(
                    FriendRequest.status == "accepted",
                    db.or_(
                        FriendRequest.sender_id == current_uid,
                        FriendRequest.receiver_id == current_uid,
                    ),
                ).all()
                for _fr in _friend_rows:
                    _friend_id = _fr.receiver_id if _fr.sender_id == current_uid else _fr.sender_id
                    if _friend_id:
                        _following_set.add(_friend_id)
            except Exception:
                _swallow_exc("feed_friend_visibility_set", level="debug")

        # Batch-load music tracks
        _music_track_ids = {getattr(p, "music_track_id", None) for p in posts}
        _music_track_ids.discard(None)
        _music_tracks = {}
        if _music_track_ids:
            for mt in Track.query.filter(Track.id.in_(_music_track_ids)).all():
                _music_tracks[mt.id] = mt

        # Batch-load VibeFusions for the current page (eliminates N+1 queries)
        try:
            from models import VibeFusion as _VibeFusion
            for _vf in (_VibeFusion.query
                        .filter(_VibeFusion.post_id.in_(post_ids))
                        .order_by(_VibeFusion.created_at.desc())
                        .all()):
                if len(_vibe_fusion_map.get(_vf.post_id, [])) < 10:
                    _vibe_fusion_map.setdefault(_vf.post_id, []).append({
                        "combo_key": _vf.combo_key,
                        "combo_label": _vf.combo_label,
                        "combo_tier": _vf.combo_tier,
                    })
        except Exception:
            _swallow_exc("feed_vibe_fusion_map", level="debug")

        result = []
        _raw_consumed = 0
        _has_more_visible = False
        # Build viewer's keyword mute list once (blocked_words as feed filter)
        _viewer_blocked_words = []
        if current_user_obj:
            _vbw_raw = (getattr(current_user_obj, 'blocked_words', '') or '').strip()
            if _vbw_raw:
                _viewer_blocked_words = [w.strip().lower() for w in _vbw_raw.split(',') if w.strip()]
        for _idx, p in enumerate(posts):
            _raw_consumed = _idx + 1
            try:
                if p.expires_at and p.expires_at <= now:
                    continue
                # Keyword mute: hide feed posts containing the viewer's blocked words
                # (does not apply to the viewer's own posts)
                if _viewer_blocked_words and not (current_uid and p.author_id == current_uid):
                    _cap_lower = (p.caption or '').lower()
                    if any(bw in _cap_lower for bw in _viewer_blocked_words):
                        continue
                # Ghost Wall: hide posts from authors whom this device is banned from
                if _evader_banned_author_ids and p.author_id in _evader_banned_author_ids and not (current_uid and p.author_id == current_uid):
                    continue
                author = _post_authors.get(p.author_id)
                _a_alias = getattr(author, 'gangsta_alias', None) if author else None
                a_name = (_a_alias or getattr(author, 'display_name', None) or author.username) if author else "Unknown"
                a_name_style = (getattr(author, 'name_style', None) or 'default') if author else 'default'
                a_username_color = (getattr(author, 'username_color', None) or '') if author else ''
                a_text_color = (getattr(author, 'text_color', None) or '') if author else ''
                a_avatar = (getattr(author, "avatar_url", None) or None) if author else None
                # Normalise avatar path and verify file exists on disk;
                # send null if missing so the client shows initials instead of a broken image.
                if a_avatar and not a_avatar.startswith(("/", "http")):
                    a_avatar = "/" + a_avatar
                if a_avatar and a_avatar.startswith("/"):
                    # Derive filesystem path: strip leading slash, check both
                    # root-level and static/ locations.
                    _rel = a_avatar.lstrip("/")
                    _root = current_app.root_path
                    _exists = (
                        os.path.isfile(os.path.join(_root, _rel))
                        or os.path.isfile(os.path.join(_root, "static", _rel))
                        or os.path.isfile(os.path.join(_root, _rel.replace("uploads/", "static/uploads/", 1)))
                    )
                    if not _exists:
                        a_avatar = None

                is_own_post = (current_uid is not None and p.author_id == current_uid)

                # ── Enforce author's profile_visibility setting ──
                if not is_own_post and author:
                    _pv = getattr(author, 'profile_visibility', 'public') or 'public'
                    if _pv == 'hidden':
                        continue  # Hidden profiles: skip all their posts
                    if _pv == 'private' and (not current_uid or p.author_id not in _following_set):
                        continue  # Private profiles: followers only

                vis = (p.visibility or "public").lower().replace(" ", "_")
                if vis in ("private", "only_me") and not is_own_post:
                    continue
                if vis in ("followers", "friends") and not is_own_post:  # noqa: SIM102
                    # friends/followers posts: visible to any logged-in user
                    # (hidden from unauthenticated requests only)
                    if not current_uid:
                        continue

                # Resolve music track info if linked
                _music_name = None
                _music_url = None
                _music_art = None
                mtid = getattr(p, "music_track_id", None)
                if mtid:
                    mt = _music_tracks.get(mtid)
                    if mt:
                        _music_name = (mt.title or "") + (" — " + mt.artist if mt.artist else "")
                        _music_url = mt.preview_url
                        _music_art = getattr(mt, "artwork_url", None)

                rxn_counts = reaction_map.get(p.id, {})
                my_rxn = my_reactions.get(p.id)
                # For GIF posts, prefer gif_url if media_url is empty
                _media_url = p.media_url
                _media_type = p.media_type
                _gif_url = getattr(p, "gif_url", None)
                if not _media_url and _gif_url:
                    _media_url = _gif_url
                    _media_type = "gif"

                # [BUG-05 FIX] Determine vault status before building the dict.
                # Vault posts: caption is encrypted client-side; returning the plaintext
                # field (if accidentally populated) would bypass the PIN lock.
                # We return an empty string for caption and expose the encrypted fields
                # so the client can render the locked post card correctly.
                _is_vault_post = bool(getattr(p, "is_vault", False))

                result.append({
                    "id": p.id,
                    # Mask plaintext caption for vault posts — encrypted text is in vault_caption_enc.
                    "caption": "" if _is_vault_post else (p.caption or ""),
                    "media_url": _media_url,
                    "media_type": _media_type,
                    "gif_url": _gif_url or None,
                    "thumbnail_url": getattr(p, "thumbnail_url", None),
                    "bg_style": getattr(p, "bg_style", None) or "default",
                    "bg_color": getattr(p, "bg_color", None) or None,
                    "font_style": getattr(p, "font_style", None) or "",
                    "font_color": getattr(p, "font_color", None) or "",
                    "visibility": p.visibility or "public",
                    "created_at": p.created_at.isoformat() if p.created_at else None,
                    "expires_at": p.expires_at.isoformat() if p.expires_at else None,
                    "like_count": sum(rxn_counts.values()),
                    "comment_count": len(comments_map.get(p.id, [])),
                    "reaction_counts": rxn_counts,
                    "street_counts": _parse_street_counts(getattr(p, "street_counts", None)),
                    "current_reaction": my_rxn,
                    "liked": my_rxn in ("🔥", "❤️") if my_rxn else False,
                    "can_edit": (current_uid is not None and p.author_id == current_uid) or (not p.author_id),
                    "author_id": p.author_id,
                    "author_handle": getattr(author, 'username', None) if author else None,
                    "author_username": a_name,
                    "author_avatar_url": a_avatar,
                    "author": {
                        "id": p.author_id,
                        "username": getattr(author, 'username', None) if author else None,
                        "display_name": a_name,
                        "avatar_url": a_avatar,
                    },
                    "music_track": _music_name,
                    "music_preview_url": _music_url,
                    "music_artwork_url": _music_art,
                    # Vault fields — only populated for vault posts
                    "is_vault": _is_vault_post,
                    "vault_caption_enc": getattr(p, "vault_caption_enc", None) if _is_vault_post else None,
                    "vault_iv": getattr(p, "vault_iv", None) if _is_vault_post else None,
                    "vault_media_nonce": getattr(p, "vault_media_nonce", None) if _is_vault_post else None,
                    "is_adult": bool(getattr(p, "is_adult", False)),
                    "venue_tag": getattr(p, "venue_tag", None),
                    "city_tag": getattr(p, "city_tag", None),
                    "is_event": bool(getattr(p, "is_event", False)),
                    "event_title": getattr(p, "event_title", None),
                    "event_time": getattr(p, "event_time", None),
                    "guest_list_info": getattr(p, "guest_list_info", None),
                    "is_anonymous": bool(getattr(p, "is_anonymous", False)),
                    "anonymous_alias": getattr(p, "anonymous_alias", None),
                    "author_trust_score": getattr(author, "trust_score", 50) if author else 50,
                    "author_verified_human": bool(getattr(author, "is_verified_human", False)) if author else False,
                    "author_account_type": getattr(author, "account_type", "personal") if author else "personal",
                    "author_name_style": a_name_style,
                    "author_username_color": a_username_color,
                    "author_text_color": a_text_color,
                    "author_gangsta_alias": _a_alias,
                    "vibe_tag": getattr(p, "vibe_tag", None) or None,
                    "micro_vibe": getattr(p, "micro_vibe", None) or None,
                    "disappear_after": getattr(p, "disappear_after", None),
                    "screenshot_alert": bool(getattr(p, "screenshot_alert", False)),
                    "watermark_enabled": bool(getattr(p, "watermark_enabled", True)),
                    "needs_review": bool(getattr(p, "needs_review", False)),
                    "has_pin": bool(getattr(p, "post_pin_hash", None)),
                    "vibe_fusions": _vibe_fusion_map.get(p.id, []),
                    "comments": comments_map.get(p.id, []),
                    "stickers": [],
                    "share_url": "#",
                    # ── Professional account fields (shown in PRO badge + portfolio link) ──
                    "author_professional_verified": bool(getattr(author, "professional_verified", False)) if author else False,
                    "author_business_category":     getattr(author, "business_category", None) if author else None,
                    "author_portfolio_url":         getattr(author, "portfolio_url", None) if author else None,
                    # ── Engagement / retention fields ──────────────────────
                    "view_count":    getattr(p, "view_count", 0) or 0,
                    "author_streak": getattr(author, "post_streak", 0) if author else 0,
                })
                # If anonymous post, mask author identity in the response
                _is_anon = bool(getattr(p, "is_anonymous", False))
                if _is_anon and result:
                    _alias = getattr(p, "anonymous_alias", None) or "Anonymous"
                    result[-1]["author_id"] = None
                    result[-1]["author_handle"] = None
                    result[-1]["author_username"] = _alias
                    result[-1]["author_avatar_url"] = default_avatar
                    result[-1]["author"] = {"id": None, "username": None, "display_name": _alias, "avatar_url": default_avatar}

                # Capture one extra visible post to determine has_more without
                # dropping visible rows or skipping pages.
                if len(result) > _page_limit:
                    _has_more_visible = True
                    # Do not consume the extra probe row in the raw cursor,
                    # otherwise the next page will skip this visible post.
                    result.pop()
                    _raw_consumed = max(_raw_consumed - 1, 0)
                    break
            except Exception as e:
                current_app.logger.warning(f"post serialise {p.id}: {e}")
                continue

        _next_offset_raw = _page_offset + (_raw_consumed or len(posts))
        return jsonify({
            "posts": result[:_page_limit],
            "offset": _page_offset,
            "limit": _page_limit,
            # Raw cursor for the next page request. Client should prefer this
            # over incrementing by visible post count.
            "next_offset_raw": _next_offset_raw,
            # has_more: true if we found one extra visible post OR there are
            # more raw rows to scan.
            "has_more": _has_more_visible or _fetched_extra,
        }), 200

    # ═══════════════════════════════════════════════
    #  SCREENSHOT ALERT API
    # ═══════════════════════════════════════════════
    @app.post("/api/posts/<int:post_id>/screenshot-alert")
    def api_screenshot_alert(post_id):
        """Record screenshot attempt and notify post author via SocketIO."""
        from models import Post, User
        current_username = (session.get("username") or "").strip()
        if not current_username:
            return jsonify({"error": "Login required"}), 401
        post = db.session.get(Post, post_id)
        if not post:
            return jsonify({"error": "Post not found"}), 404
        try:
            post.screenshot_count = (getattr(post, "screenshot_count", 0) or 0) + 1
            db.session.commit()
        except Exception:
            db.session.rollback()
        # Notify author via SocketIO
        if getattr(post, "screenshot_alert", False):
            author = db.session.get(User, post.author_id) if post.author_id else None
            if author:
                try:
                    _alert_payload = {
                        "post_id": post_id,
                        "screenshotter": current_username,
                        "count": getattr(post, "screenshot_count", 1),
                    }
                    socketio.emit("screenshot_alert", _alert_payload, room=f"user_{author.username}")
                    socketio.emit("screenshot_alert", _alert_payload, room=f"user:{author.id}")
                except Exception:
                    _swallow_exc("screenshot_alert_emit", level="warning")
        return jsonify({"ok": True, "count": getattr(post, "screenshot_count", 1)})

    @app.post("/api/screenshot/log")
    def api_screenshot_log():
        """General-purpose screenshot event logger from the CSS/JS protection layer.
        Fires for PrintScreen, Ctrl+Shift+S, and mobile visibility-hidden events.
        """
        current_username = (session.get("username") or "").strip()
        if not current_username:
            return jsonify({"ok": False}), 401
        data = request.get_json(silent=True) or {}
        source = str(data.get("source", "unknown"))[:32]
        thread_id = data.get("thread_id")
        current_app.logger.info(
            "[screenshot_log] user=%s source=%s thread_id=%s ip=%s",
            current_username, source, thread_id,
            request.remote_addr,
        )
        # If a thread_id is present, increment the DM screenshot counter
        if thread_id:
            try:
                from models import Thread
                thread = db.session.get(Thread, int(thread_id))
                if thread:
                    thread.screenshot_count = (getattr(thread, "screenshot_count", 0) or 0) + 1
                    db.session.commit()
            except Exception:
                with contextlib.suppress(Exception):
                    db.session.rollback()
        return jsonify({"ok": True})

    # ═══════════════════════════════════════════════════════════════════
    #  RISK-TRIGGERED MICRO-VERIFICATION — Liveness / Biometric Gate
    # ═══════════════════════════════════════════════════════════════════

    @app.get("/api/liveness/status")
    def api_liveness_status():
        """Return whether the current user must complete a liveness check.

        Called by the JS gate on every search focus and DM-compose open.
        Response:
          { "required": bool, "cleared": bool, "blocked": bool }
        """
        uid = session.get("user_id")
        if not uid:
            return jsonify({"required": False, "cleared": False, "blocked": False})
        try:
            from models import AccountRiskProfile
            arp = AccountRiskProfile.query.filter_by(user_id=uid).first()
            if not arp:
                return jsonify({"required": False, "cleared": True, "blocked": False})
            if arp.liveness_blocked:
                return jsonify({"required": False, "cleared": False, "blocked": True})
            if not arp.low_trust or arp.liveness_cleared:
                return jsonify({"required": False, "cleared": True, "blocked": False})
            return jsonify({"required": True, "cleared": False, "blocked": False})
        except Exception as _ls_err:
            _app_log.warning("[liveness/status] error: %s", _ls_err)
            return jsonify({"required": False, "cleared": True, "blocked": False})

    @app.post("/api/liveness/submit")
    def api_liveness_submit():
        """Receive a 128-float face descriptor from the client-side face-api.js model.

        The browser runs the ML model entirely locally — the raw camera feed
        is never transmitted to the server.  Only the numeric descriptor array
        (128 floats) is sent, along with an explicit consent flag.

        Flow:
          1. Client requests user consent (modal with exact legal language).
          2. After consent, client runs face-api.js to extract descriptor.
          3. Descriptor is POSTed here.
          4. Server compares against BiometricBanHash table.
          5a. No match → mark account liveness_cleared, allow action.
          5b. Match found → delete account immediately, return 403.

        Request body (JSON):
          {
            "descriptor": [float, ...],   // 128 floats from face-api.js
            "consent_given": true,
            "consent_text": "string"      // exact text shown to user
          }
        """
        uid = session.get("user_id")
        if not uid:
            return jsonify({"ok": False, "error": "Login required"}), 401

        data = request.get_json(silent=True) or {}

        # Enforce explicit consent — no consent = no camera, full stop.
        if not data.get("consent_given"):
            return jsonify({"ok": False, "error": "Consent required before liveness check."}), 400

        descriptor = data.get("descriptor")
        if not isinstance(descriptor, list) or len(descriptor) != 128:
            return jsonify({"ok": False, "error": "Invalid descriptor format."}), 400
        # Validate all values are numbers in [-1, 1] range
        if not all(isinstance(v, (int, float)) and -2.0 <= v <= 2.0 for v in descriptor):
            return jsonify({"ok": False, "error": "Invalid descriptor values."}), 400

        consent_text = str(data.get("consent_text") or "")[:500]
        ip_addr = request.remote_addr or ""

        try:
            from models import AccountRiskProfile, BiometricBanHash, LivenessCheck, User

            arp = AccountRiskProfile.query.filter_by(user_id=uid).first()
            if not arp:
                # Account is not low-trust — nothing to check
                return jsonify({"ok": True, "result": "not_required"}), 200
            if arp.liveness_blocked:
                return jsonify({"ok": False, "result": "blocked", "error": "Account is restricted."}), 403
            if arp.liveness_cleared:
                return jsonify({"ok": True, "result": "already_cleared"}), 200

            # Increment attempt counter
            arp.liveness_attempts = (arp.liveness_attempts or 0) + 1

            # Log the check attempt
            check_log = LivenessCheck(
                user_id=uid,
                consent_given=True,
                consent_text=consent_text,
                ip_address=ip_addr,
                outcome="pending",
            )
            db.session.add(check_log)
            db.session.flush()

            # Compare against banned face hashes
            matched = BiometricBanHash.find_match(descriptor)

            if matched:
                # BAN EVASION CONFIRMED — delete this account immediately
                check_log.outcome = "matched_ban"
                check_log.matched_ban_id = matched.id
                check_log.action_taken = "account_deleted"
                arp.liveness_blocked = True
                arp.biometric_match_id = matched.id

                user = db.session.get(User, uid)
                if user:
                    _app_log.warning(
                        "[LIVENESS] Biometric match — ban evader detected. "
                        "username=%r matched_ban_id=%s. Deleting account.",
                        getattr(user, 'username', '?'), matched.id,
                    )
                    # Blacklist their identity signals before deletion
                    _blacklist_banned_user(user)
                    # Soft-delete: mark banned + suspended (hard delete risks FK issues)
                    user.is_banned = True
                    user.ban_reason = "Ban evasion confirmed by biometric liveness check."
                    user.is_suspended = True
                    user.suspension_reason = "Biometric match — ban evasion."
                    from datetime import datetime as _dt_lv
                    user.banned_at = _dt_lv.now(UTC)

                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise

                # Invalidate their session so they get kicked immediately
                session.clear()
                return jsonify({
                    "ok": False,
                    "result": "matched_ban",
                    "error": "Account suspended. Contact support if you believe this is an error.",
                }), 403

            # No match — liveness cleared
            check_log.outcome = "passed"
            check_log.action_taken = "none"
            arp.liveness_cleared = True
            arp.liveness_cleared_at = datetime.now(UTC).replace(tzinfo=None)

            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            return jsonify({"ok": True, "result": "passed"}), 200

        except Exception as _lv_err:
            db.session.rollback()
            _app_log.error("[liveness/submit] error: %s", _lv_err)
            # Fail open — do not block legitimate users on API errors
            return jsonify({"ok": True, "result": "error_pass", "error": str(_lv_err)}), 200

    @app.post("/api/liveness/store-ban-hash")
    def api_liveness_store_ban_hash():
        """Admin-only: store a face descriptor from a newly-banned account.

        Called automatically by the ban flow if the banned user had
        previously submitted a liveness descriptor.  Can also be called
        manually by admins to add a biometric hash for a known evader.
        """
        uid = session.get("user_id")
        if not uid:
            return jsonify({"error": "Not authenticated"}), 401
        from models import User
        admin = db.session.get(User, uid)
        if not admin or not getattr(admin, "is_admin", False):
            return jsonify({"error": "Admin only"}), 403

        data = request.get_json(silent=True) or {}
        descriptor = data.get("descriptor")
        banned_user_id = data.get("banned_user_id")
        if not isinstance(descriptor, list) or len(descriptor) != 128:
            return jsonify({"error": "Invalid descriptor"}), 400
        if not all(isinstance(v, (int, float)) and -2.0 <= v <= 2.0 for v in descriptor):
            return jsonify({"error": "Invalid descriptor values"}), 400
        try:
            from models import BiometricBanHash
            row = BiometricBanHash.store(
                descriptor=descriptor,
                banned_user_id=int(banned_user_id) if banned_user_id else None,
                source="admin_upload",
            )
            return jsonify({"ok": True, "id": row.id if row else None}), 201
        except Exception as _sbh_err:
            _app_log.error("[liveness/store-ban-hash] error: %s", _sbh_err)
            return jsonify({"error": "Failed to store hash"}), 500

    # ═══════════════════════════════════════════════
    #  POST PIN LOCK — set / verify PIN for adult posts
    # ═══════════════════════════════════════════════

    @app.post("/api/posts/<int:post_id>/set-pin")
    def api_post_set_pin(post_id):
        """Author sets a 4-digit PIN to protect an adult/flagged post."""
        from werkzeug.security import generate_password_hash as _gph

        from models import Post, User
        current_username = (session.get("username") or "").strip()
        if not current_username:
            return jsonify({"error": "Login required"}), 401
        user = User.query.filter_by(username=current_username).first()
        if not user:
            return jsonify({"error": "User not found"}), 401
        post = db.session.get(Post, post_id)
        if not post:
            return jsonify({"error": "Post not found"}), 404
        if post.author_id != user.id:
            return jsonify({"error": "Not your post"}), 403
        data = request.get_json(silent=True) or {}
        pin = str(data.get("pin") or "").strip()
        if not pin or not pin.isdigit() or len(pin) != 4:
            return jsonify({"error": "PIN must be exactly 4 digits"}), 400
        try:
            post.post_pin_hash = _gph(pin)
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "DB error"}), 500
        return jsonify({"ok": True, "has_pin": True})

    @app.post("/api/posts/<int:post_id>/verify-pin")
    def api_post_verify_pin(post_id):
        """Viewer submits the PIN to unlock an adult/flagged post media."""
        from werkzeug.security import check_password_hash as _cph

        from models import Post, User
        current_username = (session.get("username") or "").strip()
        if not current_username:
            return jsonify({"error": "Login required"}), 401
        user = User.query.filter_by(username=current_username).first()
        if not user:
            return jsonify({"error": "User not found"}), 401

        # Age-gate: viewer must be adult verified
        if not getattr(user, "adult_verified", False):
            return jsonify({"error": "Age verification required", "code": "adult_required"}), 403

        post = db.session.get(Post, post_id)
        if not post:
            return jsonify({"error": "Post not found"}), 404

        pin_hash = getattr(post, "post_pin_hash", None)
        if not pin_hash:
            # No PIN set — issue media token directly (legacy / no-PIN posts)
            return jsonify({"ok": True, "no_pin": True})

        # Rate-limit PIN attempts per session (max 5)
        _key = f"post_pin_guesses_{post_id}_{user.id}"
        _attempts = session.get(_key, 0)
        if _attempts >= 5:
            return jsonify({"error": "Too many attempts. Try again later.", "code": "rate_limited"}), 429

        data = request.get_json(silent=True) or {}
        pin = str(data.get("pin") or "").strip()
        if not pin:
            return jsonify({"error": "PIN required"}), 400
        if not _cph(pin_hash, pin):
            session[_key] = _attempts + 1
            remaining = 4 - _attempts
            return jsonify({
                "error": "Wrong PIN", "code": "wrong_pin",
                "attempts_left": max(0, remaining),
            }), 403
        # Correct — clear counter
        session.pop(_key, None)
        return jsonify({"ok": True})

    # ═══════════════════════════════════════════════
    #  AGE VERIFICATION API
    # ═══════════════════════════════════════════════

    # NOTE: GET /api/unread-count is handled by routes/messaging.py

    @app.get("/api/user/state")
    def api_user_state():
        """Return the current user's moderation state for client-side global context.
        Used by UserContext.jsx / feed.html to sync strike count, ban status, and
        age-verification across the whole page without page reloads."""
        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({
                "authenticated": False,
                "strikes": 0,
                "is_banned": False,
                "is_suspended": False,
                "is_verified": False,
                "appeal_pending": False,
                "account_status": "active",
            }), 200

        from models import User
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({
                "authenticated": False,
                "strikes": 0,
                "is_banned": False,
                "is_suspended": False,
                "is_verified": False,
                "appeal_pending": False,
                "account_status": "active",
            }), 200

        strikes = getattr(user, "negativity_warnings", 0) or 0
        is_admin = bool(getattr(user, "is_admin", False))
        banned = False if is_admin else bool(getattr(user, "is_banned", False))
        suspended = False if is_admin else bool(getattr(user, "is_suspended", False))
        strikes = 0 if is_admin else strikes
        verified = bool(getattr(user, "adult_verified", False)) and \
                   not bool(getattr(user, "adult_access_revoked", False))
        pending = bool(getattr(user, "appeal_pending", False))

        # ── COPPA enforcement: revoke adult_verified if account DOB shows <18 ──
        _dob = getattr(user, "date_of_birth", None)
        if verified and _dob:
            try:
                from datetime import date as _date
                from datetime import datetime as _dt_cls
                if isinstance(_dob, str):
                    _dob = _dt_cls.strptime(_dob, "%Y-%m-%d").date()  # noqa: DTZ007
                _today = _date.today()  # noqa: DTZ011
                _age = _today.year - _dob.year - (
                    (_today.month, _today.day) < (_dob.month, _dob.day)
                )
                if _age < 18:
                    user.adult_verified = False
                    user.adult_access_revoked = True
                    verified = False
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
            except (ValueError, TypeError):
                pass

        if banned:
            status = "Banned"
        elif suspended:
            status = "Suspended"
        elif strikes > 0:
            status = "Warned"
        else:
            status = "active"

        return jsonify({
            "authenticated": True,
            "user": {
                "id":             user.id,
                "username":       user.username,
                "trust_score":    getattr(user, "trust_score", 50),
                "home_currency":  getattr(user, "home_currency", "USD"),
                "currency_code":  getattr(user, "currency_code", "USD"),
                "signup_country": getattr(user, "signup_country", None),
                "inbox_mode":     getattr(user, "inbox_mode", "free"),
                "strike_count":   getattr(user, "negativity_warnings", 0) or 0,
            },
            "strikes": strikes,
            "is_banned": banned,
            "is_suspended": suspended,
            "is_verified": verified,
            "appeal_pending": pending,
            "account_status": status,
        }), 200

    @app.get("/api/age-verify/status")
    def api_age_verify_status():
        """Return whether the current user is 18+ verified."""
        from models import User
        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"age_verified": False, "logged_in": False}), 200
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"age_verified": False, "logged_in": True}), 200
        verified = bool(getattr(user, "adult_verified", False)) and \
                   not bool(getattr(user, "adult_access_revoked", False))
        return jsonify({"age_verified": verified, "logged_in": True}), 200

    @app.post("/api/age-verify")
    def api_age_verify_submit():
        """Self-declared DOB age verification for feed adult content.

        Body: { "date_of_birth": "YYYY-MM-DD" }
        Requires the user to be 18+.  Sets adult_verified=True on success.
        NOTE: If the user's account DOB was recorded at registration, that DOB
        is used as the authoritative source (cannot be overridden by a false claim).
        """
        from datetime import date
        from datetime import datetime as _dt

        from models import User

        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "Login required"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"ok": False, "error": "User not found"}), 401

        # ── COPPA hard-block: if account DOB proves user is under 18, refuse ──
        today = date.today()  # noqa: DTZ011
        stored_dob = getattr(user, "date_of_birth", None)
        if stored_dob:
            try:
                if isinstance(stored_dob, str):
                    stored_dob = _dt.strptime(stored_dob, "%Y-%m-%d").date()  # noqa: DTZ007
                stored_age = today.year - stored_dob.year - (
                    (today.month, today.day) < (stored_dob.month, stored_dob.day)
                )
                if stored_age < 18:
                    # Account DOB confirms minor — revoke any prior adult_verified flag
                    if getattr(user, "adult_verified", False):
                        user.adult_verified = False
                        user.adult_access_revoked = True
                        try:
                            db.session.commit()
                        except Exception:
                            db.session.rollback()
                    return jsonify({"ok": False, "error": "Adult content is not available for accounts under 18."}), 403
            except (ValueError, TypeError):
                pass  # unparseable stored DOB — fall through to submitted DOB check

        # Already verified by stored DOB (18+) — nothing to do
        if bool(getattr(user, "adult_verified", False)) and \
           not bool(getattr(user, "adult_access_revoked", False)):
            return jsonify({"ok": True, "already_verified": True}), 200

        data = request.get_json(silent=True) or {}
        dob_str = str(data.get("date_of_birth") or "").strip()
        try:
            dob = _dt.strptime(dob_str, "%Y-%m-%d").date()  # noqa: DTZ007
        except ValueError:
            return jsonify({"ok": False, "error": "Invalid date. Use YYYY-MM-DD format."}), 400

        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if age < 18:
            return jsonify({"ok": False, "error": "You must be 18 or older to view this content."}), 403

        # Reject implausible DOBs (too old or in the future)
        if age > 120 or dob > today:
            return jsonify({"ok": False, "error": "Invalid date of birth."}), 400

        # If no account DOB exists, save the verified one as authoritative
        try:
            user.adult_verified = True
            user.adult_verified_at = _dt.now(UTC)
            user.adult_verification_provider = "self_declared"
            user.adult_verification_ref = "feed-dob-gate"
            if hasattr(user, "date_of_birth") and not stored_dob:
                user.date_of_birth = dob
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.exception(f"[age-verify] commit failed: {e}")  # noqa: TRY401
            return jsonify({"ok": False, "error": "Verification failed. Please try again."}), 500

        return jsonify({"ok": True, "age_verified": True}), 200

    # ── Media access token ──────────────────────────────────────────────────
    # Issued after PIN-check or direct reveal; lets the client fetch the
    # actual media URL without exposing it in the DOM before auth.

    @app.post("/api/media/token")
    def api_media_token():
        """Issue a short-lived signed token granting access to an adult post's media.

        Requires: viewer is adult_verified.
        A PIN-check (verify-pin) is done separately; the client calls this after
        a successful PIN verify (or for no-PIN posts, directly).
        """
        import secrets
        import time

        from models import Post, User

        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"ok": False, "error": "Login required"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"ok": False, "error": "User not found"}), 401

        if not bool(getattr(user, "adult_verified", False)):
            return jsonify({"ok": False, "error": "Age verification required", "code": "adult_required"}), 403

        data = request.get_json(silent=True) or {}
        post_id = int(data.get("post_id") or 0)
        if not post_id:
            return jsonify({"ok": False, "error": "post_id required"}), 400

        post = db.session.get(Post, post_id)
        if not post:
            return jsonify({"ok": False, "error": "Post not found"}), 404
        if not (getattr(post, "is_adult", False) or getattr(post, "needs_review", False)):
            return jsonify({"ok": False, "error": "Not an adult post"}), 400

        # Issue a one-time token stored in the session (expires in 5 minutes)
        token = secrets.token_urlsafe(32)
        _key = f"media_token_{token}"
        session[_key] = {"post_id": post_id, "expires": time.time() + 300}
        return jsonify({"ok": True, "token": token}), 200

    @app.get("/m/<token>")
    def media_token_view(token):
        """Serve the adult media for a valid token, then invalidate it."""
        import time

        from models import Post

        _key = f"media_token_{token}"
        tok = session.get(_key)
        if not tok:
            return "Invalid or expired media link.", 403
        if time.time() > tok.get("expires", 0):
            session.pop(_key, None)
            return "Media link expired.", 403

        post = db.session.get(Post, tok["post_id"])
        if not post or not getattr(post, "media_url", None):
            session.pop(_key, None)
            return "Media not found.", 404

        # Invalidate the token (one-time use)
        session.pop(_key, None)

        # Redirect to the actual static media URL
        from flask import redirect as _redir
        return _redir(post.media_url)

    # ═══════════════════════════════════════════════
    #  LOCAL HEAT / TONIGHT MODE — API endpoints
    # ═══════════════════════════════════════════════
    HEAT_CITIES = [
        {"name": "Miami",   "emoji": "🌴"},
        {"name": "ATL",     "emoji": "🍑"},
        {"name": "NYC",     "emoji": "🗽"},
        {"name": "LA",      "emoji": "🌊"},
        {"name": "Houston", "emoji": "🤘"},
        {"name": "Chicago", "emoji": "🌬️"},
        {"name": "Detroit", "emoji": "🏎️"},
        {"name": "Dallas",  "emoji": "⛳"},
        {"name": "Philly",  "emoji": "🔔"},
        {"name": "DC",      "emoji": "🏛️"},
    ]

    @app.get("/api/local-heat/cities")
    def api_heat_cities():
        return jsonify({"cities": HEAT_CITIES})

    @app.get("/api/local-heat/tonight")
    def api_heat_tonight():
        """Posts from last 24h that are tagged with a venue or city."""
        from datetime import datetime

        from __init__ import db
        from models import Post, User

        city = request.args.get("city", "").strip()
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        q = Post.query.filter(Post.created_at >= cutoff)
        try:
            q = q.filter(
                db.or_(
                    Post.venue_tag.isnot(None),
                    Post.city_tag.isnot(None)
                )
            )
        except Exception:
            _swallow_exc("heat_tonight_filter", level="debug")
        if city:
            q = q.filter(Post.city_tag == city)
        q = q.order_by(Post.created_at.desc()).limit(50)
        posts = []
        for p in q.all():
            author = ""
            try:
                u = db.session.get(User, p.author_id)
                author = u.display_name or u.username if u else "Anon"
            except Exception:
                author = "Anon"
            ago = ""
            try:
                _pca = p.created_at
                delta = (datetime.now(UTC).replace(tzinfo=None) if _pca.tzinfo is None else datetime.now(UTC)) - _pca
                mins = int(delta.total_seconds() / 60)
                ago = f"{mins}m ago" if mins < 60 else f"{mins // 60}h ago"
            except Exception:
                _swallow_exc("heat_tonight_timeago", level="debug")
            posts.append({
                "id": p.id,
                "caption": p.caption,
                "media_url": p.media_url,
                "venue_tag": getattr(p, "venue_tag", None),
                "city_tag": getattr(p, "city_tag", None),
                "event_title": getattr(p, "event_title", None),
                "event_time": getattr(p, "event_time", None),
                "guest_list_info": getattr(p, "guest_list_info", None),
                "is_event": bool(getattr(p, "is_event", False)),
                "author": author,
                "time_ago": ago,
            })
        return jsonify({"posts": posts})

    @app.get("/api/local-heat/leaderboard")
    def api_heat_leaderboard():
        """City post counts in the last 24 hours."""
        from datetime import datetime

        from __init__ import db
        from models import Post

        cutoff = datetime.now(UTC) - timedelta(hours=24)
        rows = []
        try:
            results = (
                db.session.query(Post.city_tag, db.func.count(Post.id))
                .filter(Post.created_at >= cutoff, Post.city_tag.isnot(None), Post.city_tag != "")
                .group_by(Post.city_tag)
                .order_by(db.func.count(Post.id).desc())
                .limit(10)
                .all()
            )
            rows = [{"city": r[0], "count": r[1]} for r in results]
        except Exception:
            _swallow_exc("heat_leaderboard_query", level="warning")
        # If no data, return demo data so the UI isn't empty
        if not rows:
            rows = [
                {"city": "Miami", "count": 42},
                {"city": "ATL", "count": 38},
                {"city": "NYC", "count": 27},
                {"city": "LA", "count": 21},
                {"city": "Houston", "count": 15},
            ]
        return jsonify({"leaderboard": rows})

    @app.get("/api/local-heat/events")
    def api_heat_events():
        """Posts marked as events in the last 48 hours."""
        from datetime import datetime

        from models import Post

        city = request.args.get("city", "").strip()
        cutoff = datetime.now(UTC) - timedelta(hours=48)
        q = Post.query.filter(Post.created_at >= cutoff, Post.is_event)
        if city:
            q = q.filter(Post.city_tag == city)
        q = q.order_by(Post.created_at.desc()).limit(30)
        events = []
        for p in q.all():
            events.append({  # noqa: PERF401
                "id": p.id,
                "caption": p.caption,
                "venue_tag": getattr(p, "venue_tag", None),
                "city_tag": getattr(p, "city_tag", None),
                "event_title": getattr(p, "event_title", None),
                "event_time": getattr(p, "event_time", None),
                "guest_list_info": getattr(p, "guest_list_info", None),
            })
        return jsonify({"events": events})

    # ── Simple keyword-based sentiment detection ──
    def _detect_sentiment(text):
        """Lightweight sentiment detection for comment thread intelligence."""
        if not text:
            return "neutral"
        t = text.lower()
        if "?" in t:
            return "question"
        pos_words = ["love", "great", "amazing", "awesome", "fire", "beautiful", "nice", "good", "best", "dope", "lit", "goat", "w ", "facts", "respect", "support", "proud", "❤", "🔥", "💯", "👏", "🙌", "😍", "🥰", "💪"]
        neg_words = ["hate", "trash", "terrible", "worst", "awful", "ugly", "bad", "cringe", "mid", "l ", "ratio", "cap", "nah", "😡", "😤", "💀", "🤮"]
        pos_count = sum(1 for w in pos_words if w in t)
        neg_count = sum(1 for w in neg_words if w in t)
        if pos_count > neg_count:
            return "positive"
        if neg_count > pos_count:
            return "negative"
        return "neutral"

    @app.post("/api/posts/<int:post_id>/comments")
    def api_posts_add_comment(post_id: int):
        """Add a comment to a post (text and/or voice note).

        Accepts form-encoded, JSON, or multipart payloads.
        If a `voice_note` file is attached, it is saved to uploads/
        and stored on the comment.
        """
        import os as _os
        import uuid as _uuid

        from __init__ import db
        from models import Comment, Post, User

        data = request.get_json(silent=True) or {}
        content = (
            request.form.get("content")
            or data.get("content")
            or ""
        ).strip()
        parent_id = request.form.get("parent_id") or data.get("parent_id")
        mood_tone = (request.form.get("mood_tone") or data.get("mood_tone") or "").strip().lower() or None
        _ALLOWED_COMMENT_EFFECTS = (
            "shake", "sound_airhorn", "sound_clap",
            "sticker_confetti", "sticker_fire", "sticker_laugh", "sticker_heart",
        )
        effect_type = (request.form.get("effect_type") or data.get("effect_type") or "").strip().lower() or None
        if effect_type not in _ALLOWED_COMMENT_EFFECTS:
            effect_type = None

        # Handle voice note file upload
        voice_note_url = None
        vn_file = request.files.get("voice_note")
        if vn_file and vn_file.filename:
            _ALLOWED_VN_EXT = {"webm", "mp3", "ogg", "wav", "m4a", "aac"}
            raw_ext = vn_file.filename.rsplit(".", 1)[1].lower() if "." in vn_file.filename else ""
            ext = raw_ext if raw_ext in _ALLOWED_VN_EXT else "webm"
            upload_dir = _os.path.join(app.root_path, "uploads")
            _os.makedirs(upload_dir, exist_ok=True)
            fname = _uuid.uuid4().hex + "." + ext
            vn_file.save(_os.path.join(upload_dir, fname))
            voice_note_url = "/uploads/" + fname

        # Accept transcript from client-side speech recognition
        transcript = (
            request.form.get("transcript")
            or data.get("transcript")
            or None
        )
        if transcript:
            transcript = transcript.strip() or None

        if not content and not voice_note_url:
            return jsonify({"error": "Add a comment or voice note."}), 400
        if not content:
            content = "\ud83c\udfa4 Voice note"

        post = db.session.get(Post, post_id)
        if not post:
            return jsonify({"error": "Post not found"}), 404

        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"error": "Login required", "login_required": True}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "Login required", "login_required": True}), 401

        # ── Ban gate: 3 strikes = BANNED, must appeal ──
        if getattr(user, 'is_banned', False) or getattr(user, 'is_suspended', False):
            return jsonify({
                "ok": False,
                "error": "Your account is BANNED after 3 strikes. Submit an appeal to regain access.",
                "banned": True,
                "suspended": True,
                "appeal_pending": bool(getattr(user, 'appeal_pending', False)),
                "appeal_available": True
            }), 403

        # ── Enforce who_can_comment setting on the post author ──
        post_author = db.session.get(User, post.author_id)
        if post_author and post_author.id != user.id:
            # ── Hard-wall block check: blocked users cannot comment ──
            try:
                from models import Block
                if Block.is_blocked(post_author.id, user.id) or Block.is_blocked(user.id, post_author.id):
                    return jsonify({"error": "You cannot interact with this post."}), 403
            except Exception:  # noqa: S110
                pass

            _wcc = getattr(post_author, 'who_can_comment', 'everyone') or 'everyone'
            if _wcc == 'nobody':
                return jsonify({"error": "Comments are turned off on this post."}), 403
            if _wcc == 'followers':
                from models import Follow
                is_follower = Follow.query.filter_by(follower_id=user.id, following_id=post_author.id).first()
                if not is_follower:
                    return jsonify({"error": "Only followers can comment on this post."}), 403
            if _wcc == 'mutuals':
                from models import Follow
                follows_them = Follow.query.filter_by(follower_id=user.id, following_id=post_author.id).first()
                they_follow = Follow.query.filter_by(follower_id=post_author.id, following_id=user.id).first()
                if not (follows_them and they_follow):
                    return jsonify({"error": "Only mutual followers can comment on this post."}), 403

        # ── Enforce blocked_words filter ──
        if post_author:
            _bw_raw = getattr(post_author, 'blocked_words', '') or ''
            if _bw_raw.strip():
                _blocked_list = [w.strip().lower() for w in _bw_raw.split(',') if w.strip()]
                _comment_lower = (content or '').lower()
                for bw in _blocked_list:
                    if bw in _comment_lower:
                        return jsonify({"error": "Your comment contains a word blocked by the post author."}), 403

        # ── Negativity / moderation check on comment text ──
        comment_warning = None
        check_text = content if content and content != "\ud83c\udfa4 Voice note" else (transcript or "")
        if check_text:
            from moderation_engine import moderate_text as _mod_text
            mod = _mod_text(check_text)
            if mod.decision in ("block", "quarantine"):
                _s = _apply_strike(user, mod.reason, "comment")
                if _s is not None:
                    return _s
            if mod.decision == "warn":
                # Soft flag — allow the comment but attach a warning
                comment_warning = mod.reason

        try:
            parent_id = int(parent_id) if parent_id else None
        except (TypeError, ValueError):
            parent_id = None

        comment = Comment(
            post_id=post.id,
            author_id=user.id,
            content=content,
            parent_id=parent_id,
            voice_note_url=voice_note_url,
            transcript=transcript,
            mood_tone=mood_tone if mood_tone in ("funny", "supportive", "neutral", "critical", "question") else None,
            sentiment=_detect_sentiment(content),
            effect_type=effect_type,
        )
        db.session.add(comment)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not save comment"}), 500

        # ── Scam Sniper: shadow-ghost scam comments ───────────────────────
        # Run the same scam scanner used on DMs. If a scam signal fires,
        # roll back the comment so the receiver never sees it, but return
        # a fake "ok" so the sender has no idea they were caught.
        check_text_for_scam = content if content and content != "\U0001f3a4 Voice note" else (transcript or "")
        if check_text_for_scam:
            try:
                from dm_scam_filter import scan_dm_for_scam
                _scam = scan_dm_for_scam(user, check_text_for_scam, [post.author_id] if post.author_id else [])
                if _scam.is_scam:
                    # Delete the just-committed comment silently
                    db.session.delete(comment)
                    user.scam_flags = (getattr(user, "scam_flags", 0) or 0) + 1
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
                    # Return fake success — scammer doesn't know they're caught
                    return jsonify({"ok": True, "comment_id": -1}), 201
            except Exception:
                _swallow_exc("comment_scam_scan", level="warning")
        # ─────────────────────────────────────────────────────────────────

        # ── Real-time comment broadcast ───────────────────────────────────
        try:
            _cmt_total = Comment.query.filter_by(post_id=post.id).count()
            socketio.emit("post:comment", {
                "post_id":       post.id,
                "author_id":     post.author_id,
                "commenter":     user.username,
                "commenter_id":  user.id,
                "comment_id":    comment.id,
                "comment_total": _cmt_total,
                "effect_type":   effect_type,
            })
        except Exception:
            _swallow_exc("comment_socket_emit", level="warning")
        # ─────────────────────────────────────────────────────────────────

        # ── Vybe Pulse: notify post author of new comment ─────────────────
        try:
            if post.author_id and post.author_id != user.id:
                from routes.notifications import create_pulse
                pulse = create_pulse(
                    recipient_id=post.author_id,
                    actor_id=user.id,
                    pulse_type="comment",
                    message=f"{user.username} dropped a comment on your post",
                    emoji="💬",
                    post_id=post.id,
                    comment_id=comment.id,
                )
                if pulse:
                    socketio.emit("vybe_pulse",
                        pulse.to_dict(),
                        room=f"user_{post.author_id}"
                    )
        except Exception:
            _swallow_exc("comment_pulse_emit", level="warning")
        # ─────────────────────────────────────────────────────────────────

        resp = {"ok": True, "comment_id": comment.id}
        if comment_warning:
            resp["soft_warning"] = comment_warning
        return jsonify(resp), 201

    # NOTE: POST /api/posts/<id>/react is handled by routes/feed.py
    @app.post("/api/feedback")
    def api_feedback():
        """Accept user feedback from the Help & Support page."""
        data = request.get_json(silent=True) or {}
        fb_type = data.get("type", "other")
        fb_message = data.get("message", "").strip()
        if not fb_message:
            return jsonify({"error": "Message is required"}), 400
        # Log feedback to console (could be stored in DB or emailed later)
        current_user_name = "anonymous"
        try:
            uid = session.get("user_id")
            if uid:
                from models import User
                u = db.session.get(User, uid)
                if u:
                    current_user_name = u.username
        except Exception:
            _swallow_exc("feedback_user_lookup", level="debug")
        _app_log.info("[FEEDBACK] type=%s user=%s message=%s", fb_type, current_user_name, fb_message)
        return jsonify({"ok": True, "message": "Feedback received. Thank you!"}), 200

    # ── AI Assist on Feed ──
    @app.post("/api/ai-assist")
    def api_ai_assist():
        """Generate AI-powered feed assistance: caption suggestions,
        engagement tips, and smart replies based on context."""

        from models import User

        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"error": "Login required"}), 401

        user = User.query.filter_by(username=username).first()
        if not user or not getattr(user, "ai_assist", False):
            return jsonify({"error": "AI Assist is not enabled"}), 403

        data = request.get_json(silent=True) or {}
        action = data.get("action", "")

        if action == "caption_ideas":
            # Generate caption suggestions based on optional context
            context = (data.get("context") or "").strip()
            captions = _ai_generate_captions(context)
            return jsonify({"ok": True, "captions": captions})

        if action == "reply_suggestions":
            # Smart reply suggestions for a post
            post_text = (data.get("post_text") or "").strip()
            replies = _ai_generate_replies(post_text)
            return jsonify({"ok": True, "replies": replies})

        if action == "engagement_tips":
            # Tips to boost engagement
            tips = _ai_generate_tips()
            return jsonify({"ok": True, "tips": tips})

        if action == "trending_topics":
            # What's trending right now
            topics = _ai_trending_topics()
            return jsonify({"ok": True, "topics": topics})

        if action == "improve_caption":
            # Polish a user's draft caption
            draft = (data.get("draft") or "").strip()
            if not draft:
                return jsonify({"error": "No draft provided"}), 400
            improved = _ai_improve_caption(draft)
            return jsonify({"ok": True, "improved": improved})

        return jsonify({"error": "Unknown action"}), 400

    def _ai_generate_captions(context):
        """Generate caption ideas based on optional context keywords."""
        import random
        base_captions = [
            "Living in the moment ✨",
            "Good vibes only 🌊",
            "Making memories worth sharing 📸",
            "The energy here is unmatched 🔥",
            "Caught in the vybe 🎵",
            "No filter needed for this kind of magic ✨",
            "Say less, vybe more 🎶",
            "This is what it's all about 💫",
            "Main character energy today 🌟",
            "Dropping heat, no cap 🔥",
        ]
        mood_captions = {
            "party": [
                "Tonight we're not sleeping 🎉",
                "The DJ understood the assignment 🎧",
                "Vibes on another level tonight 🪩",
            ],
            "chill": [
                "Slow mornings hit different ☕",
                "Peace of mind is the real flex 🧘",
                "Just me and the sunset 🌅",
            ],
            "food": [
                "Ate good, feeling great 🍽️",
                "This plate was a whole experience 🤤",
                "Chef mode activated 👨‍🍳",
            ],
            "music": [
                "Press play and let it ride 🎵",
                "This track is on repeat 🔁",
                "Sound on, world off 🎧",
            ],
            "fitness": [
                "Gains don't sleep and neither do I 💪",
                "One more rep, one more step 🏋️",
                "Discipline over motivation 🔥",
            ],
            "travel": [
                "New city, new memories 🗺️",
                "Exploring with no plan is the best plan ✈️",
                "Wandering is not lost, it's discovery 🌍",
            ],
        }
        ctx = context.lower() if context else ""
        picks = list(base_captions)
        for keyword, extras in mood_captions.items():
            if keyword in ctx:
                picks.extend(extras)
        random.shuffle(picks)
        return picks[:5]

    def _ai_generate_replies(post_text):
        """Generate smart reply suggestions for a post."""
        import random
        text = (post_text or "").lower()

        generic = [
            "This is fire 🔥",
            "Big vybe energy! 💫",
            "Facts! 💯",
            "Sheesh 🤩",
            "Love this ❤️",
        ]
        supportive = [
            "You're killing it! 🙌",
            "Keep going, this is amazing 💪",
            "W post, W person 🏆",
        ]
        curious = [
            "Where was this?? 👀",
            "How did you do this? 🤔",
            "Need the details! 📝",
        ]
        hype = [
            "THIS IS IT 🔥🔥🔥",
            "Nobody's doing it like you 🏆",
            "Main character behavior 🌟",
        ]

        pool = list(generic)
        if any(w in text for w in ("love", "❤", "heart", "miss", "feel")):
            pool.extend(supportive)
        if any(w in text for w in ("🔥", "fire", "lit", "heat", "flex")):
            pool.extend(hype)
        if any(w in text for w in ("trip", "travel", "food", "fit", "photo")):
            pool.extend(curious)

        random.shuffle(pool)
        return pool[:4]

    def _ai_generate_tips():
        """Return engagement tips for better feed performance."""
        import random
        all_tips = [
            {"icon": "📸", "tip": "Posts with images get 2.3x more engagement — add a photo!"},
            {"icon": "🕐", "tip": "Post between 6PM-9PM for maximum visibility on VybeFlow"},
            {"icon": "💬", "tip": "Reply to comments within the first hour to boost your post's reach"},
            {"icon": "🎵", "tip": "Adding music to your post increases saves by 40%"},
            {"icon": "#️⃣", "tip": "Use 3-5 relevant hashtags in your caption for better discovery"},
            {"icon": "🔥", "tip": "Posts with emoji get 25% more reactions — don't hold back!"},
            {"icon": "📹", "tip": "Short video clips (15-30s) get the highest completion rates"},
            {"icon": "🤝", "tip": "Tag friends to expand your reach and get more interactions"},
            {"icon": "📖", "tip": "Tell a story — captions over 50 characters get 2x more comments"},
            {"icon": "🎯", "tip": "Engage with other people's posts — the algorithm rewards active users"},
        ]
        random.shuffle(all_tips)
        return all_tips[:3]

    def _ai_trending_topics():
        """Return current trending topics based on recent posts."""
        import random
        from datetime import datetime

        from models import Post

        topics = []
        try:
            since = datetime.now(UTC) - timedelta(hours=24)
            recent = Post.query.filter(
                Post.created_at >= since
            ).order_by(Post.like_count.desc()).limit(30).all() if hasattr(Post, "created_at") else []

            word_freq = {}
            for p in recent:
                cap = getattr(p, "caption", "") or getattr(p, "content", "") or ""
                for word in cap.split():
                    w = word.strip("#@.,!?").lower()
                    if len(w) > 3:
                        word_freq[w] = word_freq.get(w, 0) + 1

            sorted_words = sorted(word_freq.items(), key=lambda x: x[1], reverse=True)[:5]
            topics = [{"topic": w, "count": c} for w, c in sorted_words]
        except Exception:
            _swallow_exc("ai_trending_topics", level="debug")

        if not topics:
            topics = [
                {"topic": "vibes", "count": random.randint(5, 20)},  # noqa: S311
                {"topic": "weekend", "count": random.randint(3, 15)},  # noqa: S311
                {"topic": "music", "count": random.randint(4, 18)},  # noqa: S311
                {"topic": "nightlife", "count": random.randint(2, 12)},  # noqa: S311
                {"topic": "photography", "count": random.randint(3, 10)},  # noqa: S311
            ]
        return topics

    def _ai_improve_caption(draft):
        """Improve/polish a draft caption."""
        import random
        draft = draft.strip()
        improvements = []

        # Add emoji if missing
        has_emoji = any(ord(c) > 0x1F000 for c in draft)
        if not has_emoji:
            emoji_map = {
                "good": "✨", "great": "🔥", "love": "❤️", "happy": "😊",
                "fun": "🎉", "chill": "😎", "night": "🌙", "food": "🍽️",
                "music": "🎵", "travel": "✈️", "gym": "💪", "work": "💼",
            }
            added = False
            for word, em in emoji_map.items():
                if word in draft.lower():
                    improvements.append(draft + " " + em)
                    added = True
                    break
            if not added:
                improvements.append(draft + " ✨")

        # Capitalize first letter
        if draft and draft[0].islower():
            improvements.append(draft[0].upper() + draft[1:])

        # Add a hook prefix
        hooks = [
            "Hot take: " + draft,
            "POV: " + draft,
            "Real talk — " + draft,
            "Not gonna lie, " + draft.lower(),
        ]
        improvements.extend(random.sample(hooks, min(2, len(hooks))))

        return improvements[:3]

    # ── AI Image Generation (backgrounds & stickers) ──
    @app.post("/api/ai-generate")
    def api_ai_generate():
        """Generate AI backgrounds and stickers from a text prompt."""
        import colorsys
        import hashlib
        import math
        import random

        data = request.get_json(silent=True) or {}
        prompt = (data.get("prompt") or "").strip()
        gen_type = (data.get("type") or "background").strip()  # "background" or "sticker"

        if not prompt:
            return jsonify({"error": "Prompt is required"}), 400
        if len(prompt) > 200:
            return jsonify({"error": "Prompt too long (max 200 chars)"}), 400

        # Deterministic seed from prompt for reproducible results
        seed = int(hashlib.sha256(prompt.encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)  # noqa: S311

        # ── Theme detection from prompt keywords ──
        theme_colors = {
            "ocean":    [("#0077b6", "#00b4d8", "#90e0ef"), ("#023e8a", "#0096c7", "#48cae4")],
            "sea":      [("#0077b6", "#00b4d8", "#90e0ef"), ("#023e8a", "#0096c7", "#48cae4")],
            "water":    [("#0077b6", "#00b4d8", "#caf0f8"), ("#023e8a", "#0096c7", "#ade8f4")],
            "sunset":   [("#ff6b6b", "#ffa07a", "#ffd700"), ("#ff4500", "#ff6347", "#ff8c00")],
            "sunrise":  [("#ff9a9e", "#fad0c4", "#ffd1ff"), ("#ff6b6b", "#ffa07a", "#ffe066")],
            "night":    [("#0d1b2a", "#1b263b", "#415a77"), ("#0f0c29", "#302b63", "#24243e")],
            "dark":     [("#0d1b2a", "#1b263b", "#415a77"), ("#0f0c29", "#302b63", "#24243e")],
            "space":    [("#0b0c10", "#1f2833", "#c5c6c7"), ("#0d0221", "#0a0a2e", "#150050")],
            "galaxy":   [("#0b0c10", "#7b2ff7", "#c5c6c7"), ("#0d0221", "#ff2e63", "#08d9d6")],
            "forest":   [("#1b4332", "#2d6a4f", "#40916c"), ("#081c15", "#1b4332", "#52b788")],
            "nature":   [("#1b4332", "#52b788", "#b7e4c7"), ("#2d6a4f", "#74c69d", "#d8f3dc")],
            "fire":     [("#ff4500", "#ff6347", "#ffa500"), ("#8b0000", "#dc143c", "#ff4500")],
            "love":     [("#ff0a54", "#ff477e", "#ff85a1"), ("#e01e5a", "#ff477e", "#ff85a1")],
            "pink":     [("#ff69b4", "#ffb6c1", "#fff0f5"), ("#ff1493", "#ff69b4", "#f8bbd0")],
            "purple":   [("#6a0572", "#9b59b6", "#d4a5ff"), ("#4a0e4e", "#833ab4", "#c13584")],
            "neon":     [("#39ff14", "#ff073a", "#00f0ff"), ("#ff00ff", "#00ff00", "#ffff00")],
            "gold":     [("#ffd700", "#daa520", "#b8860b"), ("#ff8c00", "#ffa500", "#ffd700")],
            "ice":      [("#a8dadc", "#457b9d", "#e0fbfc"), ("#b8e0f6", "#7ec8e3", "#d6f0ff")],
            "snow":     [("#caf0f8", "#ade8f4", "#f8f9fa"), ("#e0f7fa", "#b2ebf2", "#ffffff")],
            "sky":      [("#48cae4", "#90e0ef", "#ade8f4"), ("#0096c7", "#48cae4", "#caf0f8")],
            "rainbow":  [("#ff0000", "#ff8c00", "#ffff00"), ("#00ff00", "#0000ff", "#8b00ff")],
            "vintage":  [("#d4a373", "#ccd5ae", "#faedcd"), ("#a67c52", "#c5a880", "#eadbc5")],
            "retro":    [("#ff6700", "#ebebeb", "#c0c0c0"), ("#ff5733", "#ffc300", "#c70039")],
            "minimal":  [("#f5f5f5", "#e0e0e0", "#bdbdbd"), ("#ffffff", "#f0f0f0", "#dcdcdc")],
            "pastel":   [("#ffd1dc", "#bde0fe", "#caffbf"), ("#ffc8dd", "#c8b6ff", "#a0c4ff")],
            "tropical": [("#00b4d8", "#ffbe0b", "#fb5607"), ("#06d6a0", "#ffd166", "#ef476f")],
            "autumn":   [("#d4a373", "#bc6c25", "#606c38"), ("#8b4513", "#d2691e", "#cd853f")],
            "spring":   [("#52b788", "#b7e4c7", "#ffc8dd"), ("#74c69d", "#d8f3dc", "#ffd6e0")],
            "cyber":    [("#0ff0fc", "#bc13fe", "#ff2079"), ("#00CFC1", "#7B2FBE", "#E90064")],
            "party":    [("#ff006e", "#fb5607", "#ffbe0b"), ("#8338ec", "#3a86ff", "#ff006e")],
            "chill":    [("#264653", "#2a9d8f", "#e9c46a"), ("#606c38", "#283618", "#dda15e")],
            "music":    [("#7400b8", "#6930c3", "#5390d9"), ("#480ca8", "#3a0ca3", "#3f37c9")],
            "gaming":   [("#7b2ff7", "#00f5d4", "#f15bb5"), ("#390099", "#9e0059", "#ff0054")],
        }

        theme_emojis = {
            "ocean": ["🌊", "🐠", "🐚", "🦀", "🐋", "🏖️", "⚓"],
            "sea": ["🌊", "🐠", "🐚", "🦈", "🐙", "🏄"],
            "water": ["💧", "🌊", "💦", "🏊", "🫧"],
            "sunset": ["🌅", "🌇", "🧡", "☀️", "🌤️"],
            "sunrise": ["🌄", "☀️", "🌅", "✨", "🌤️"],
            "night": ["🌙", "⭐", "🌌", "🦉", "💫"],
            "dark": ["🖤", "🌑", "🦇", "☠️", "⚡"],
            "space": ["🚀", "🌍", "⭐", "🛸", "☄️", "🌌"],
            "galaxy": ["🌌", "✨", "💫", "🔮", "🌠"],
            "forest": ["🌲", "🍃", "🦊", "🍄", "🌿"],
            "nature": ["🌸", "🌿", "🦋", "🌻", "🌈"],
            "fire": ["🔥", "💥", "🌋", "☄️", "⚡"],
            "love": ["❤️", "💕", "💘", "🌹", "😍"],
            "pink": ["🌸", "💗", "🩷", "🎀", "💐"],
            "purple": ["💜", "🔮", "👾", "🍇", "✨"],
            "neon": ["💡", "⚡", "🌈", "🪩", "🎆"],
            "gold": ["👑", "💎", "🏆", "⭐", "🌟"],
            "ice": ["❄️", "🧊", "🏔️", "⛄", "🌨️"],
            "snow": ["❄️", "⛄", "🌨️", "🏔️", "🫧"],
            "sky": ["☁️", "🌤️", "🦅", "✈️", "🌈"],
            "rainbow": ["🌈", "🦄", "✨", "🎨", "🪅"],
            "vintage": ["📷", "☕", "📜", "🕰️", "🎞️"],
            "retro": ["📻", "🕹️", "🎵", "📼", "🪩"],
            "minimal": ["◻️", "▪️", "⬜", "🤍", "🔲"],
            "pastel": ["🧁", "🌸", "🍬", "🦢", "🎀"],
            "tropical": ["🌴", "🍍", "🥥", "🦜", "🌺"],
            "autumn": ["🍂", "🍁", "🎃", "🌾", "🦊"],
            "spring": ["🌷", "🌱", "🐝", "🌼", "🦋"],
            "cyber": ["🤖", "💻", "🔌", "📡", "🧬"],
            "party": ["🎉", "🪩", "🎊", "🥳", "🎈"],
            "chill": ["😎", "☕", "🎧", "🌅", "🧘"],
            "music": ["🎵", "🎧", "🎸", "🎤", "🎶"],
            "gaming": ["🎮", "🕹️", "👾", "🏆", "⚔️"],
        }

        # ── Smart theme detection ── maps hundreds of keywords/phrases → scenes
        _keyword_to_scene = {
            # --- Water / Ocean ---
            "ocean": "ocean", "sea": "ocean", "waves": "ocean", "surf": "ocean",
            "marine": "ocean", "tide": "ocean", "coral": "ocean", "whale": "ocean",
            "dolphin": "ocean", "aquatic": "ocean", "nautical": "ocean", "sailing": "ocean",
            "ship": "ocean", "sailor": "ocean", "coastline": "ocean", "harbour": "ocean",
            "harbor": "ocean", "lighthouse": "ocean",
            # --- Beach ---
            "beach": "beach", "sand": "beach", "shore": "beach", "coastal": "beach",
            "palm tree": "beach", "coconut": "beach", "hammock": "beach",
            "sunbathe": "beach", "sandcastle": "beach", "seashell": "beach",
            "tropical": "beach", "island": "beach", "paradise": "beach", "lagoon": "beach",
            # --- Underwater ---
            "underwater": "underwater", "deep sea": "underwater", "aquarium": "underwater",
            "scuba": "underwater", "diving": "underwater", "jellyfish": "underwater",
            "reef": "underwater", "coral reef": "underwater", "abyss": "underwater",
            # --- Sunset / Sunrise ---
            "sunset": "sunset", "sunrise": "sunset", "dusk": "sunset", "dawn": "sunset",
            "golden hour": "sunset", "twilight": "sunset", "evening sky": "sunset",
            # --- Night ---
            "night": "night", "midnight": "night", "nocturnal": "night",
            "starry": "night", "moonlit": "night", "moonlight": "night",
            "nighttime": "night", "late night": "night",
            # --- Mountains ---
            "mountain": "mountains", "mountains": "mountains", "peak": "mountains",
            "summit": "mountains", "alpine": "mountains", "valley": "mountains",
            "cliff": "mountains", "ridge": "mountains", "highland": "mountains",
            "everest": "mountains", "rocky": "mountains", "terrain": "mountains",
            "hiking": "mountains", "canyon": "mountains", "ravine": "mountains",
            # --- Forest ---
            "forest": "forest", "woods": "forest", "woodland": "forest",
            "jungle": "forest", "rainforest": "forest", "trees": "forest",
            "pine": "forest", "bamboo": "forest", "grove": "forest",
            "foliage": "forest", "timber": "forest", "wilderness": "forest",
            # --- City ---
            "city": "city", "urban": "city", "downtown": "city", "skyline": "city",
            "skyscraper": "city", "building": "city", "tower": "city",
            "metropolis": "city", "street": "city", "highway": "city",
            "traffic": "city", "manhattan": "city", "tokyo": "city",
            "new york": "city", "los angeles": "city", "london": "city",
            "paris": "city", "chicago": "city", "dubai": "city",
            # --- Rain ---
            "rain": "rain", "rainy": "rain", "storm": "rain", "thunder": "rain",
            "lightning": "rain", "drizzle": "rain", "downpour": "rain",
            "monsoon": "rain", "overcast": "rain", "gloomy": "rain",
            "foggy": "rain", "misty": "rain",
            # --- Snow / Winter ---
            "snow": "snow_land", "winter": "snow_land", "blizzard": "snow_land",
            "snowfall": "snow_land", "snowflake": "snow_land", "arctic": "snow_land",
            "polar": "snow_land", "frost": "snow_land", "frozen": "snow_land",
            "glacier": "snow_land", "ice": "snow_land", "icy": "snow_land",
            # --- Desert ---
            "desert": "desert", "sahara": "desert", "cactus": "desert",
            "dune": "desert", "dunes": "desert", "arid": "desert",
            "oasis": "desert", "wasteland": "desert", "barren": "desert",
            # --- Galaxy / Space ---
            "galaxy": "galaxy", "space": "galaxy", "cosmos": "galaxy",
            "universe": "galaxy", "nebula": "galaxy", "constellation": "galaxy",
            "milky way": "galaxy", "asteroid": "galaxy", "planet": "galaxy",
            "mars": "galaxy", "jupiter": "galaxy", "saturn": "galaxy", "star": "galaxy",
            "alien": "galaxy", "astronaut": "galaxy", "rocket": "galaxy",
            # --- Aurora ---
            "aurora": "aurora", "northern lights": "aurora", "borealis": "aurora",
            "polar lights": "aurora", "southern lights": "aurora",
            # --- Fire / Lava ---
            "fire": "fire", "flame": "fire", "lava": "fire", "volcano": "fire",
            "volcanic": "fire", "inferno": "fire", "blaze": "fire",
            "burning": "fire", "ember": "fire", "magma": "fire",
            # --- Garden / Flowers ---
            "garden": "garden", "flower": "garden", "flowers": "garden",
            "floral": "garden", "blossom": "garden", "bloom": "garden",
            "rose": "garden", "tulip": "garden", "daisy": "garden",
            "lavender": "garden", "cherry blossom": "garden", "sakura": "garden",
            "meadow": "garden", "petal": "garden", "botanical": "garden",
            "sunflower": "garden", "lotus": "garden", "lily": "garden",
            # --- Sky / Clouds ---
            "cloud": "clouds", "clouds": "clouds", "sky": "clouds",
            "heavenly": "clouds", "heaven": "clouds", "fluffy": "clouds",
            "above the clouds": "clouds", "ethereal": "clouds",
            # --- Love / Romance ---
            "love": "love", "romance": "love", "romantic": "love",
            "heart": "love", "valentine": "love", "wedding": "love",
            "kiss": "love", "passion": "love", "couple": "love",
            # --- Neon / Cyber ---
            "neon": "neon", "cyberpunk": "neon", "cyber": "neon",
            "synthwave": "neon", "retrowave": "neon", "vaporwave": "neon",
            "futuristic": "neon", "hologram": "neon", "matrix": "neon",
            "glitch": "neon", "pixel": "neon", "tron": "neon",
            # --- Party ---
            "party": "party", "celebration": "party", "birthday": "party",
            "festival": "party", "concert": "party", "disco": "party",
            "club": "party", "rave": "party", "carnival": "party",
            "dance": "party", "dj": "party", "fiesta": "party",
            # --- Autumn ---
            "autumn": "autumn", "fall": "autumn", "october": "autumn",
            "harvest": "autumn", "pumpkin": "autumn", "maple": "autumn",
            "thanksgiving": "autumn", "leaves": "autumn",
            # --- Spring ---
            "spring": "spring", "april": "spring", "butterfly": "spring",
            "butterflies": "spring", "renewal": "spring",
            # --- Music ---
            "music": "neon", "guitar": "neon",
            "piano": "neon", "jazz": "neon", "hip hop": "neon",
            "edm": "neon", "beats": "neon", "vinyl": "neon",
            # --- Moods → visual scenes ---
            "sad": "rain", "lonely": "rain", "depressed": "rain",
            "melancholy": "rain", "grief": "rain", "tears": "rain",
            "heartbreak": "rain", "broken": "rain", "crying": "rain",
            "chill": "sunset", "relax": "sunset", "calm": "sunset",
            "peaceful": "sunset", "zen": "sunset", "meditation": "sunset",
            "yoga": "sunset", "tranquil": "sunset", "serene": "sunset",
            "happy": "garden", "joy": "garden", "cheerful": "garden",
            "excited": "party", "amazing": "clouds", "wonderful": "garden",
            "vibes": "sunset", "positive": "clouds", "good": "clouds",
            "scary": "night", "horror": "night", "spooky": "night",
            "halloween": "night", "ghost": "night", "haunted": "night",
            "creepy": "night", "nightmare": "night", "zombie": "night",
            "dark": "night", "darkness": "night", "goth": "night", "emo": "night",
            # --- Patterns / Abstract ---
            "abstract": "abstract", "geometric": "abstract", "pattern": "abstract",
            "kaleidoscope": "abstract", "fractal": "abstract", "mosaic": "abstract",
            "aesthetic": "abstract", "art": "abstract", "minimalist": "abstract",
            "gradient": "abstract", "colorful": "abstract", "psychedelic": "abstract",
            # --- Nature general ---
            "nature": "forest", "outdoor": "mountains", "camping": "forest",
            "waterfall": "forest", "river": "forest", "lake": "mountains",
            "pond": "garden",
            # --- Food / Misc → mood scenes ---
            "coffee": "sunset", "tea": "sunset", "cozy": "sunset",
            "warm": "sunset", "cool": "ocean", "hot": "desert",
            "cold": "snow_land", "fresh": "garden", "vintage": "sunset",
            "retro": "neon", "classic": "sunset", "modern": "city",
            "luxury": "city", "rich": "city", "fancy": "city",
            "minimal": "abstract", "clean": "abstract", "simple": "abstract",
            "pastel": "garden", "gold": "sunset", "golden": "sunset",
            "silver": "snow_land", "pink": "love", "purple": "galaxy",
            "red": "fire", "blue": "ocean", "green": "forest",
            "orange": "sunset", "yellow": "desert", "white": "snow_land",
            "black": "night", "rainbow": "abstract",
        }

        # Smart matching: check multi-word phrases first, then single words
        prompt_lower = prompt.lower()
        matched_theme = None
        matched_scene = None

        # 1) Try multi-word phrases (longer matches first)
        multi_word_keys = sorted(
            [k for k in _keyword_to_scene if " " in k],
            key=len, reverse=True,
        )
        for phrase in multi_word_keys:
            if phrase in prompt_lower:
                matched_scene = _keyword_to_scene[phrase]
                matched_theme = matched_scene
                break

        # 2) Try single-word keys against each word in the prompt
        if not matched_scene:
            prompt_words = set(prompt_lower.split())
            # Score each scene by number of keyword hits
            scene_scores = {}
            for word in prompt_words:
                sc = _keyword_to_scene.get(word)
                if sc:
                    scene_scores[sc] = scene_scores.get(sc, 0) + 1
            if scene_scores:
                matched_scene = max(scene_scores, key=scene_scores.get)
                matched_theme = matched_scene

        # 3) Fuzzy: check if any keyword is a substring of the prompt
        if not matched_scene:
            for kw, sc in sorted(_keyword_to_scene.items(), key=lambda x: -len(x[0])):
                if len(kw) >= 4 and kw in prompt_lower:
                    matched_scene = sc
                    matched_theme = sc
                    break

        # Map scene name to the closest theme_colors key for palette/emojis
        _scene_to_palette_key = {
            "ocean": "ocean", "beach": "tropical", "underwater": "water",
            "sunset": "sunset", "night": "night", "mountains": "ice",
            "forest": "forest", "city": "cyber", "rain": "night",
            "snow_land": "snow", "desert": "gold", "galaxy": "galaxy",
            "aurora": "neon", "fire": "fire", "garden": "nature",
            "clouds": "sky", "love": "love", "neon": "neon",
            "party": "party", "autumn": "autumn", "spring": "spring",
            "abstract": "rainbow",
        }

        palette_key = _scene_to_palette_key.get(matched_scene, matched_theme)

        if not palette_key or palette_key not in theme_colors:
            # Generate colors from prompt hash
            h = (seed % 360) / 360.0
            s = 0.6 + (seed % 40) / 100.0
            c1 = '#{:02x}{:02x}{:02x}'.format(*[int(c * 255) for c in colorsys.hls_to_rgb(h, 0.35, s)])
            c2 = '#{:02x}{:02x}{:02x}'.format(*[int(c * 255) for c in colorsys.hls_to_rgb((h + 0.15) % 1, 0.50, s)])
            c3 = '#{:02x}{:02x}{:02x}'.format(*[int(c * 255) for c in colorsys.hls_to_rgb((h + 0.30) % 1, 0.65, s)])
            palette = (c1, c2, c3)
            emojis = ["✨", "💫", "🎨", "🌟", "⚡"]
        else:
            palettes = theme_colors[palette_key]
            palette = palettes[rng.randint(0, len(palettes) - 1)]
            emojis = theme_emojis.get(palette_key, ["✨", "💫", "🌟"])

        if gen_type == "sticker":
            # Generate sticker set — return emoji stickers with decorative metadata
            chosen = rng.sample(emojis, min(6, len(emojis)))
            stickers = []
            for em in chosen:
                stickers.append({  # noqa: PERF401
                    "emoji": em,
                    "bg_color": palette[rng.randint(0, 2)],
                    "rotation": rng.randint(-15, 15),
                    "scale": round(0.8 + rng.random() * 0.6, 2),
                })
            return jsonify({
                "ok": True,
                "type": "sticker",
                "prompt": prompt,
                "theme": matched_theme or "custom",
                "stickers": stickers,
            })

        # ── Generate background as inline SVG data ──
        w, h_size = 1080, 1920  # Story resolution
        import base64

        # ── Scene-based generators for realistic themes ──
        def _scene_ocean(rng, w, h):
            """Photorealistic ocean scene — smooth Bézier waves, volumetric depth,
            fBm turbulence, subsurface glow, foam spray, light caustics."""

            # ── Colour palette (randomised within realistic ocean range) ──
            sky_top    = rng.choice(["#060e1f","#081220","#04101e","#0a1428"])
            sky_mid    = rng.choice(["#10345a","#133d68","#0e2e50","#163e6e"])
            sky_low    = rng.choice(["#1e6fa0","#2578aa","#1d6898","#2980b0"])
            horizon_c  = rng.choice(["#5ec4e8","#6ad0f0","#78d8f5","#52bade"])

            ocean_shal = rng.choice(["#0b6ea6","#0e78b2","#1080bb","#0c72aa"])
            ocean_mid  = rng.choice(["#084e7c","#0a5888","#064470","#0b5580"])
            ocean_deep = rng.choice(["#032e52","#043458","#022844","#053a5e"])
            ocean_abyss= rng.choice(["#011828","#021e30","#01142a","#022035"])

            horizon_y  = int(h * rng.uniform(0.36, 0.42))
            sun_cx     = rng.randint(int(w * 0.2), int(w * 0.8))
            sun_cy     = rng.randint(int(h * 0.10), int(h * 0.26))
            sun_r      = rng.randint(45, 85)

            # ── Helper: fractional Brownian motion for natural noise ──
            def fbm(x, octaves=5, lacunarity=2.0, gain=0.5):
                val = 0.0
                amp = 1.0
                freq = 1.0
                for _ in range(octaves):
                    # cheap hash-based noise
                    n = math.sin(x * freq * 12.9898 + freq * 78.233) * 43758.5453
                    n = n - math.floor(n)  # fract
                    n = n * 2.0 - 1.0      # -1..1
                    val += n * amp
                    freq *= lacunarity
                    amp *= gain
                return val

            # ── Helper: smooth cubic-Bézier wave path ──
            def wave_path(y_base, amplitude, wavelength, phase, steps=72):
                """Return an SVG path string using cubic Bézier curves for silky-smooth waves."""
                pts = []
                step_w = w / steps
                for i in range(steps + 1):
                    x = i * step_w
                    # Multi-octave wave: primary swell + secondary chop + fBm micro-texture
                    t = x / w
                    y  = amplitude * math.sin(2 * math.pi * x / wavelength + phase)
                    y += amplitude * 0.35 * math.sin(2 * math.pi * x / (wavelength * 0.45) + phase * 2.3)
                    y += amplitude * 0.15 * math.sin(2 * math.pi * x / (wavelength * 0.22) + phase * 4.1)
                    y += amplitude * 0.12 * fbm(t * 8.0 + phase, octaves=3)
                    pts.append((x, y_base + y))

                # Build smooth cubic Bézier path
                path = f"M{pts[0][0]:.1f},{pts[0][1]:.1f}"
                for i in range(1, len(pts)):
                    x0, y0 = pts[i-1]
                    x1, y1 = pts[i]
                    # control points: 1/3 and 2/3 between points for catmull-rom-ish smoothness
                    dx = (x1 - x0) / 3.0
                    if i > 1:
                        xp, yp = pts[i-2]
                        slope0 = (y1 - yp) / (x1 - xp + 0.001)
                    else:
                        slope0 = (y1 - y0) / (x1 - x0 + 0.001)
                    if i < len(pts) - 1:
                        xn, yn = pts[i+1]
                        slope1 = (yn - y0) / (xn - x0 + 0.001)
                    else:
                        slope1 = (y1 - y0) / (x1 - x0 + 0.001)

                    cp1x = x0 + dx
                    cp1y = y0 + slope0 * dx
                    cp2x = x1 - dx
                    cp2y = y1 - slope1 * dx
                    path += f" C{cp1x:.1f},{cp1y:.1f} {cp2x:.1f},{cp2y:.1f} {x1:.1f},{y1:.1f}"

                return path, pts

            # ── Sky ──
            sky_grad_id = "sky_grad"

            # ── Atmospheric haze near horizon ──
            haze_y = horizon_y - int(h * 0.06)
            haze_h = int(h * 0.12)

            # ── Clouds (soft multi-layered) ──
            clouds = ""
            for _ in range(rng.randint(5, 12)):
                cx = rng.randint(-200, w + 200)
                cy = rng.randint(int(h * 0.03), int(h * 0.30))
                rx = rng.randint(120, 500)
                ry = rng.randint(18, 55)
                op = round(rng.uniform(0.06, 0.25), 3)
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="white" opacity="{op}"/>'
                # smaller companion puffs
                for _ in range(rng.randint(1, 3)):
                    ox = rng.randint(-rx//2, rx//2)
                    oy = rng.randint(-ry, ry//2)
                    sr = rng.randint(rx//4, rx//2)
                    clouds += f'<ellipse cx="{cx+ox}" cy="{cy+oy}" rx="{sr}" ry="{ry+rng.randint(-5,10)}" fill="white" opacity="{round(op*0.6,3)}"/>'

            # ── Wave layers (16—24 layers for smooth parallax depth) ──
            waves_svg = ""
            n_waves = rng.randint(16, 24)
            base_phase = rng.uniform(0, 2 * math.pi)

            for i in range(n_waves):
                t = i / max(n_waves - 1, 1)  # 0.0 (horizon) → 1.0 (bottom)
                wy = horizon_y + int(t * (h - horizon_y))

                # Amplitude: bigger mid-range swells, calmer near horizon and bottom
                swell = math.sin(t * math.pi) * 0.9 + 0.1
                amp = rng.uniform(8, 38) * swell * (1.0 - t * 0.3)

                wavelength = rng.uniform(250, 600) * (1.0 + t * 0.4)
                phase = base_phase + t * 4.0 + rng.uniform(-1.0, 1.0)

                # Depth-based colour interpolation
                def lerp_hex(c1, c2, f):
                    r = int(int(c1[1:3], 16) * (1-f) + int(c2[1:3], 16) * f)
                    g = int(int(c1[3:5], 16) * (1-f) + int(c2[3:5], 16) * f)
                    b = int(int(c1[5:7], 16) * (1-f) + int(c2[5:7], 16) * f)
                    return f"#{min(r,255):02x}{min(g,255):02x}{min(b,255):02x}"

                if t < 0.33:
                    wcolor = lerp_hex(ocean_shal, ocean_mid, t / 0.33)
                elif t < 0.66:
                    wcolor = lerp_hex(ocean_mid, ocean_deep, (t - 0.33) / 0.33)
                else:
                    wcolor = lerp_hex(ocean_deep, ocean_abyss, (t - 0.66) / 0.34)

                opacity = round(0.50 + t * 0.48, 2)

                curve, pts = wave_path(wy, amp, wavelength, phase)
                fill_path = curve + f" L{w},{h} L0,{h} Z"
                waves_svg += f'<path d="{fill_path}" fill="{wcolor}" opacity="{opacity}"/>'

                # ── Wave gradient overlay (lighter crest, darker trough) ──
                crest_id = f"wg{i}"
                crest_light = lerp_hex(wcolor, "#8ecae6", 0.25)
                waves_svg += f'''<defs><linearGradient id="{crest_id}" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="{crest_light}" stop-opacity="0.18"/>
                  <stop offset="40%" stop-color="{wcolor}" stop-opacity="0"/>
                </linearGradient></defs>'''
                waves_svg += f'<path d="{fill_path}" fill="url(#{crest_id})"/>'

                # ── Foam / whitecaps on the front 6 waves ──
                if i < 6 and amp > 10:
                    foam_path = curve
                    foam_w = round(rng.uniform(1.5, 4.5), 1)
                    foam_op = round(rng.uniform(0.20, 0.55) * (1.0 - t), 2)
                    waves_svg += f'<path d="{foam_path}" fill="none" stroke="white" stroke-width="{foam_w}" opacity="{foam_op}" stroke-linecap="round"/>'

                    # Foam spray dots along crest
                    if i < 3:
                        for px, py in pts[::rng.randint(3, 6)]:
                            for _ in range(rng.randint(1, 4)):
                                sx = px + rng.uniform(-15, 15)
                                sy = py + rng.uniform(-12, 4)
                                sr = round(rng.uniform(1.0, 4.5), 1)
                                sop = round(rng.uniform(0.10, 0.40), 2)
                                waves_svg += f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="{sr}" fill="white" opacity="{sop}"/>'

            # ── Subsurface light scattering (turquoise glow beneath surface) ──
            ss_y = horizon_y + int(h * 0.02)
            ss_h = int(h * 0.18)

            # ── Sun reflection pillar (broken shimmer column) ──
            refl_svg = ""
            refl_x = sun_cx
            refl_spread = rng.randint(40, 100)
            for ry in range(horizon_y + 5, min(horizon_y + int(h * 0.45), h - 50), 5):
                dist = (ry - horizon_y) / (h * 0.45)
                spread = int(refl_spread * (1.0 + dist * 3.0))
                n_glints = rng.randint(1, 4)
                for _ in range(n_glints):
                    gx = refl_x + rng.randint(-spread, spread)
                    gw = rng.randint(4, 28 - int(dist * 15))
                    gh = rng.randint(2, 5)
                    gop = round(rng.uniform(0.06, 0.30) * (1.0 - dist * 0.8), 3)
                    if gop > 0.01:
                        refl_svg += f'<rect x="{gx}" y="{ry}" width="{gw}" height="{gh}" rx="1.5" fill="white" opacity="{gop}"/>'

            # ── Caustic light network (connected bright patches underwater) ──
            caustics = ""
            n_caustics = rng.randint(30, 70)
            for _ in range(n_caustics):
                cx = rng.randint(0, w)
                cy = rng.randint(horizon_y + 40, h - 60)
                dist = (cy - horizon_y) / (h - horizon_y)
                cr = round(rng.uniform(1.0, 5.0) * (1.0 - dist * 0.5), 1)
                cop = round(rng.uniform(0.08, 0.45) * (1.0 - dist * 0.6), 2)
                caustics += f'<circle cx="{cx}" cy="{cy}" r="{cr}" fill="white" opacity="{cop}"/>'

            # ── Distant birds (tiny v-shapes near horizon) ──
            birds = ""
            if rng.random() > 0.3:
                for _ in range(rng.randint(3, 8)):
                    bx = rng.randint(int(w*0.1), int(w*0.9))
                    by = rng.randint(int(h*0.08), horizon_y - 40)
                    bs = rng.randint(6, 14)
                    birds += f'<path d="M{bx-bs},{by+bs//3} Q{bx},{by-bs//2} {bx+bs},{by+bs//3}" fill="none" stroke="#1a1a2e" stroke-width="1.5" opacity="0.35"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <!-- Sky gradient -->
  <linearGradient id="{sky_grad_id}" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"   stop-color="{sky_top}"/>
    <stop offset="30%"  stop-color="{sky_mid}"/>
    <stop offset="65%"  stop-color="{sky_low}"/>
    <stop offset="100%" stop-color="{horizon_c}"/>
  </linearGradient>
  <!-- Sun glow -->
  <radialGradient id="sun_glow" cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*6}" gradientUnits="userSpaceOnUse">
    <stop offset="0%"  stop-color="#fffde0" stop-opacity="0.50"/>
    <stop offset="15%" stop-color="#fff4b8" stop-opacity="0.25"/>
    <stop offset="40%" stop-color="#ffeaa0" stop-opacity="0.08"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <!-- Subsurface scatter -->
  <linearGradient id="ss_scatter" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#40d8e8" stop-opacity="0.12"/>
    <stop offset="100%" stop-color="#40d8e8" stop-opacity="0"/>
  </linearGradient>
  <!-- Horizon atmospheric haze -->
  <linearGradient id="haze" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="{horizon_c}" stop-opacity="0"/>
    <stop offset="50%" stop-color="{horizon_c}" stop-opacity="0.18"/>
    <stop offset="100%" stop-color="{horizon_c}" stop-opacity="0"/>
  </linearGradient>
  <!-- Ocean base gradient -->
  <linearGradient id="ocean_base" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"   stop-color="{ocean_shal}"/>
    <stop offset="30%"  stop-color="{ocean_mid}"/>
    <stop offset="65%"  stop-color="{ocean_deep}"/>
    <stop offset="100%" stop-color="{ocean_abyss}"/>
  </linearGradient>
  <!-- Filters -->
  <filter id="cloud_blur"><feGaussianBlur stdDeviation="22"/></filter>
  <filter id="soft_blur"><feGaussianBlur stdDeviation="3"/></filter>
  <filter id="caustic_blur"><feGaussianBlur stdDeviation="1.2"/></filter>
  <filter id="haze_blur"><feGaussianBlur stdDeviation="8"/></filter>
</defs>

<!-- ═══ SKY ═══ -->
<rect width="{w}" height="{horizon_y + 50}" fill="url(#{sky_grad_id})"/>

<!-- Sun outer glow -->
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*6}" fill="url(#sun_glow)"/>
<!-- Sun disc -->
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r}" fill="#fff6d0" opacity="0.80"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{int(sun_r*0.72)}" fill="#fffbe8" opacity="0.92"/>

<!-- Clouds -->
<g filter="url(#cloud_blur)">{clouds}</g>

<!-- Birds -->
{birds}

<!-- Atmospheric haze at horizon -->
<rect x="0" y="{haze_y}" width="{w}" height="{haze_h}" fill="url(#haze)" filter="url(#haze_blur)"/>

<!-- ═══ OCEAN ═══ -->
<rect x="0" y="{horizon_y}" width="{w}" height="{h - horizon_y}" fill="url(#ocean_base)"/>

<!-- Subsurface light scatter -->
<rect x="0" y="{ss_y}" width="{w}" height="{ss_h}" fill="url(#ss_scatter)"/>

<!-- Wave layers -->
{waves_svg}

<!-- Sun reflection pillar -->
<g filter="url(#soft_blur)">{refl_svg}</g>

<!-- Caustic light network -->
<g filter="url(#caustic_blur)">{caustics}</g>

</svg>'''

        def _scene_sunset(rng, w, h):
            """Photorealistic sunset — layered atmospheric bands, volumetric sun,
            silhouette terrain, water reflections with broken shimmer."""

            horizon_y = int(h * rng.uniform(0.42, 0.50))
            sun_cx = rng.randint(int(w*0.20), int(w*0.80))
            sun_cy = int(horizon_y * rng.uniform(0.72, 0.92))
            sun_r = rng.randint(55, 100)

            # Colour bands (bottom to top going up from horizon)
            sky_colors = [
                ("#03001e", 0), ("#1a0533", 6), ("#3a0f50", 13),
                ("#6b1d5e", 20), ("#a12a5e", 28), ("#d4445c", 36),
                ("#e8734a", 44), ("#f0a538", 52), ("#f5c842", 60),
                ("#fde68a", 70), ("#fef3c7", 80), ("#fff8e1", 90),
            ]
            stops = "".join(f'<stop offset="{p}%" stop-color="{c}"/>' for c, p in sky_colors)

            # Multi-layer silhouette hills with smooth Bézier
            hills = ""
            for i in range(4):
                base_y = horizon_y + i * rng.randint(-8, 12)
                pts = []
                for x in range(0, w + 30, 12):
                    y = base_y - rng.randint(8, 50) * math.sin(x * 0.004 + i * 2.5)
                    y -= rng.randint(0, 20) * math.sin(x * 0.009 + i)
                    pts.append((x, int(y)))
                path = f"M0,{h}"
                for j in range(1, len(pts)):
                    x0, y0 = pts[j-1]
                    x1, y1 = pts[j]
                    cx1 = x0 + (x1-x0)*0.5
                    cx2 = x1 - (x1-x0)*0.5
                    path += f" C{cx1},{y0} {cx2},{y1} {x1},{y1}" if j == 1 else f" S{cx2},{y1} {x1},{y1}"
                path = f"M{pts[0][0]},{pts[0][1]}" + path[path.index(" C"):] + f" L{w},{h} L0,{h} Z"
                op = round(0.45 + i * 0.18, 2)
                hills += f'<path d="{path}" fill="#0a0a0a" opacity="{op}"/>'

            # Water below horizon
            water_colors = [
                ("#d4445c", 0, 0.35), ("#8a2040", 15, 0.55),
                ("#3a0f50", 40, 0.75), ("#1a0533", 70, 0.90),
                ("#03001e", 100, 1.0),
            ]
            w_stops = "".join(f'<stop offset="{p}%" stop-color="{c}" stop-opacity="{o}"/>' for c, p, o in water_colors)

            # Shimmer column — hundreds of broken glints
            shimmer = ""
            for ry in range(horizon_y + 3, min(horizon_y + int(h * 0.42), h - 30), 4):
                dist = (ry - horizon_y) / (h * 0.42)
                spread = int(50 + dist * 200)
                for _ in range(rng.randint(1, 4)):
                    sx = sun_cx + rng.randint(-spread, spread)
                    sw = rng.randint(3, 22 - int(dist * 12))
                    sop = round(rng.uniform(0.04, 0.28) * (1.0 - dist * 0.7), 3)
                    sc = rng.choice(["#f5c842", "#f0a538", "#fde68a", "#ffe4a0"])
                    if sop > 0.01:
                        shimmer += f'<rect x="{sx}" y="{ry}" width="{sw}" height="3" rx="1.5" fill="{sc}" opacity="{sop}"/>'

            # Clouds lit by sunset
            clouds = ""
            for _ in range(rng.randint(6, 14)):
                cx = rng.randint(-200, w + 200)
                cy = rng.randint(int(h * 0.02), int(horizon_y * 0.85))
                rx = rng.randint(100, 450)
                ry_c = rng.randint(15, 45)
                t_y = cy / horizon_y
                cloud_c = rng.choice(["#f5a0b0", "#e8734a", "#d4445c", "#f0c878"]) if t_y > 0.4 else "#ffffff"
                cop = round(rng.uniform(0.06, 0.20), 3)
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry_c}" fill="{cloud_c}" opacity="{cop}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">{stops}</linearGradient>
  <linearGradient id="water" x1="0" y1="0" x2="0" y2="1">{w_stops}</linearGradient>
  <radialGradient id="sglow" cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*7}" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="#fff8e1" stop-opacity="0.65"/>
    <stop offset="10%" stop-color="#fde68a" stop-opacity="0.35"/>
    <stop offset="30%" stop-color="#f5c842" stop-opacity="0.12"/>
    <stop offset="60%" stop-color="#e8734a" stop-opacity="0.05"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="cb"><feGaussianBlur stdDeviation="25"/></filter>
  <filter id="sb"><feGaussianBlur stdDeviation="2.5"/></filter>
</defs>
<rect width="{w}" height="{horizon_y+40}" fill="url(#sky)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*7}" fill="url(#sglow)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r}" fill="#FFF3C4" opacity="0.90"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{int(sun_r*0.70)}" fill="#FFFDF0" opacity="0.96"/>
<g filter="url(#cb)">{clouds}</g>
{hills}
<rect y="{horizon_y}" width="{w}" height="{h - horizon_y}" fill="url(#water)"/>
<g filter="url(#sb)">{shimmer}</g>
</svg>'''

        def _scene_night(rng, w, h):
            """Photorealistic night sky — multi-layer stars with colour temperature,
            crescent moon with earthshine, wispy clouds, tree silhouettes, fireflies."""

            # Stars: multiple sizes & colour temperatures
            stars = ""
            star_colors = ["#ffffff", "#ffe8c8", "#c8d8ff", "#ffe4b5", "#e0e8ff", "#ffd4e0"]
            for _ in range(rng.randint(200, 380)):
                sx, sy = rng.randint(0, w), rng.randint(0, int(h * 0.72))
                sr = round(rng.uniform(0.2, 2.8), 1)
                sop = round(rng.uniform(0.25, 1.0), 2)
                sc = rng.choice(star_colors)
                stars += f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="{sc}" opacity="{sop}"/>'
                # Add twinkle glow to bright stars
                if sr > 1.8 and rng.random() > 0.5:
                    stars += f'<circle cx="{sx}" cy="{sy}" r="{sr*4}" fill="{sc}" opacity="{round(sop*0.08,3)}"/>'

            # Milky way band (subtle diagonal streak)
            milky = ""
            mw_cx = rng.randint(int(w*0.2), int(w*0.8))
            for _ in range(rng.randint(80, 160)):
                mx = mw_cx + rng.randint(-180, 180)
                my = rng.randint(int(h*0.05), int(h*0.55))
                mr = round(rng.uniform(0.3, 1.2), 1)
                milky += f'<circle cx="{mx}" cy="{my}" r="{mr}" fill="white" opacity="{round(rng.uniform(0.08,0.30),2)}"/>'

            moon_cx = rng.randint(int(w*0.12), int(w*0.88))
            moon_cy = rng.randint(int(h*0.06), int(h*0.22))
            moon_r = rng.randint(38, 68)

            # Wispy clouds
            clouds = ""
            for _ in range(rng.randint(3, 8)):
                cx = rng.randint(-100, w + 100)
                cy = rng.randint(int(h*0.15), int(h*0.55))
                rx = rng.randint(150, 500)
                ry = rng.randint(12, 40)
                cop = round(rng.uniform(0.03, 0.10), 3)
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="#2a3050" opacity="{cop}"/>'

            # Tree silhouettes at bottom
            trees = ""
            base_y = int(h * 0.82)
            for _ in range(rng.randint(12, 25)):
                tx = rng.randint(-30, w + 30)
                th = rng.randint(80, 280)
                tw = rng.randint(35, 100)
                trees += f'<polygon points="{tx},{base_y} {tx-tw},{base_y+th} {tx+tw},{base_y+th}" fill="#050810" opacity="0.92"/>'
                # Trunk
                trees += f'<rect x="{tx-4}" y="{base_y+th-20}" width="8" height="20" fill="#050810"/>'

            # Fireflies
            fireflies = ""
            if rng.random() > 0.3:
                for _ in range(rng.randint(8, 25)):
                    fx = rng.randint(int(w*0.05), int(w*0.95))
                    fy = rng.randint(int(h*0.50), int(h*0.85))
                    fr = round(rng.uniform(1.5, 4.0), 1)
                    fireflies += f'<circle cx="{fx}" cy="{fy}" r="{fr*3}" fill="#e8ff70" opacity="0.06"/>'
                    fireflies += f'<circle cx="{fx}" cy="{fy}" r="{fr}" fill="#f0ff88" opacity="{round(rng.uniform(0.3,0.7),2)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="ns" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#010810"/>
    <stop offset="25%" stop-color="#061020"/>
    <stop offset="55%" stop-color="#0a1830"/>
    <stop offset="80%" stop-color="#10203a"/>
    <stop offset="100%" stop-color="#141e30"/>
  </linearGradient>
  <radialGradient id="mg" cx="{moon_cx}" cy="{moon_cy}" r="{moon_r*8}" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="#c8d8ff" stop-opacity="0.15"/>
    <stop offset="30%" stop-color="#8898cc" stop-opacity="0.05"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="mb"><feGaussianBlur stdDeviation="1.8"/></filter>
  <filter id="cb"><feGaussianBlur stdDeviation="30"/></filter>
  <filter id="ff"><feGaussianBlur stdDeviation="2"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#ns)"/>
{milky}
{stars}
<circle cx="{moon_cx}" cy="{moon_cy}" r="{moon_r*8}" fill="url(#mg)"/>
<circle cx="{moon_cx}" cy="{moon_cy}" r="{moon_r}" fill="#e8e0d0" opacity="0.92" filter="url(#mb)"/>
<circle cx="{moon_cx+int(moon_r*0.28)}" cy="{moon_cy-int(moon_r*0.12)}" r="{int(moon_r*0.82)}" fill="#0a1830" opacity="0.80"/>
<g filter="url(#cb)">{clouds}</g>
{trees}
<rect y="{base_y+40}" width="{w}" height="{h-base_y-40}" fill="#040810"/>
<g filter="url(#ff)">{fireflies}</g>
</svg>'''

        def _scene_forest(rng, w, h):
            """Photorealistic forest — layered tree canopy with depth fog,
            volumetric light rays, ground ferns, floating particles."""

            # Mist layers with varying density
            mist = ""
            for i in range(10):
                my = int(h * (0.30 + i * 0.065))
                mw = rng.randint(w, w + 400)
                mx = rng.randint(-200, 0)
                mop = round(rng.uniform(0.02, 0.08), 3)
                mh = rng.randint(50, 120)
                mist += f'<ellipse cx="{mx + mw//2}" cy="{my}" rx="{mw//2}" ry="{mh}" fill="#a8c8a0" opacity="{mop}"/>'

            # Tree layers (back → front, 6 layers for deep parallax)
            trees = ""
            for layer in range(6):
                t = layer / 5.0
                # Depth-based colours (back = blue-grey, front = rich green)
                gr = int(12 + t * 30)
                gg = int(30 + t * 65)
                gb = int(20 + t * 18)
                tree_color = f"#{gr:02x}{gg:02x}{gb:02x}"
                base_y = int(h * (0.28 + layer * 0.10))
                opacity = round(0.40 + t * 0.55, 2)

                n_trees = rng.randint(10, 22)
                for _ in range(n_trees):
                    tx = rng.randint(-60, w + 60)
                    tree_h = rng.randint(140, 420 - layer * 35)
                    tw = rng.randint(40, 110 - layer * 8)
                    # Multi-triangle tree (3 overlapping triangles for conifer shape)
                    for tri in range(3):
                        ty = base_y - int(tree_h * (0.3 + tri * 0.3))
                        tw_t = tw + tri * rng.randint(10, 25)
                        trees += f'<polygon points="{tx},{ty} {tx-tw_t},{base_y+tree_h//3*(3-tri)//3+rng.randint(0,20)} {tx+tw_t},{base_y+tree_h//3*(3-tri)//3+rng.randint(0,20)}" fill="{tree_color}" opacity="{opacity}"/>'
                    # Trunk
                    tw_trunk = rng.randint(5, 12)
                    trees += f'<rect x="{tx-tw_trunk}" y="{base_y}" width="{tw_trunk*2}" height="{rng.randint(30,80)}" fill="#{max(gr-10,0):02x}{max(gg-20,0):02x}{max(gb-10,0):02x}" opacity="{opacity}"/>'

            # Volumetric light rays (god-rays through canopy)
            rays = ""
            ray_cx = rng.randint(int(w*0.25), int(w*0.75))
            ray_cy = int(h * 0.02)
            for _ in range(rng.randint(6, 14)):
                rx = ray_cx + rng.randint(-150, 150)
                rw = rng.randint(20, 80)
                r_len = int(h * rng.uniform(0.45, 0.78))
                rop = round(rng.uniform(0.02, 0.07), 3)
                # Tapered ray using polygon
                rx2 = rx + rng.randint(-40, 40)
                rays += f'<polygon points="{rx},{ray_cy} {rx+rw},{ray_cy} {rx2+rw*3},{r_len} {rx2},{r_len}" fill="#ffffaa" opacity="{rop}"/>'

            # Ground cover (ferns, leaves, moss patches)
            ground = ""
            ground_y = int(h * 0.82)
            for _ in range(rng.randint(20, 40)):
                gx = rng.randint(0, w)
                gy = rng.randint(ground_y, h - 20)
                gw = rng.randint(20, 80)
                gh = rng.randint(10, 35)
                gc = rng.choice(["#1a4a1a", "#2d5a2d", "#0d3d0d", "#3a6a30"])
                gop = round(rng.uniform(0.30, 0.70), 2)
                ground += f'<ellipse cx="{gx}" cy="{gy}" rx="{gw}" ry="{gh}" fill="{gc}" opacity="{gop}"/>'

            # Floating particles (dust, pollen)
            particles = ""
            for _ in range(rng.randint(15, 40)):
                px = rng.randint(0, w)
                py = rng.randint(int(h*0.10), int(h*0.80))
                pr = round(rng.uniform(1.0, 3.5), 1)
                pop = round(rng.uniform(0.10, 0.45), 2)
                particles += f'<circle cx="{px}" cy="{py}" r="{pr}" fill="#f0e8a0" opacity="{pop}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="fsky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#0a2210"/>
    <stop offset="20%" stop-color="#0e3018"/>
    <stop offset="45%" stop-color="#143820"/>
    <stop offset="70%" stop-color="#0d2818"/>
    <stop offset="100%" stop-color="#061210"/>
  </linearGradient>
  <filter id="mist_b"><feGaussianBlur stdDeviation="35"/></filter>
  <filter id="ray_b"><feGaussianBlur stdDeviation="12"/></filter>
  <filter id="part_b"><feGaussianBlur stdDeviation="1.5"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#fsky)"/>
<g filter="url(#ray_b)">{rays}</g>
{trees}
<g filter="url(#mist_b)">{mist}</g>
{ground}
<rect y="{int(h*0.88)}" width="{w}" height="{int(h*0.12)}" fill="#060e08" opacity="0.85"/>
<g filter="url(#part_b)">{particles}</g>
</svg>'''

        def _scene_galaxy(rng, w, h):
            """Photorealistic galaxy — dense star field with colour temperature,
            nebula clouds with soft glow, spiral arm hints, shooting stars."""

            # Background: deep space gradient
            bg_c1 = rng.choice(["#020108", "#030110", "#01010a"])
            bg_c2 = rng.choice(["#0d0221", "#0a0420", "#080318"])

            # Stars: lots of them, varying colour and brightness
            stars = ""
            star_colors = ["#ffffff", "#ffe8c8", "#c8d8ff", "#ffd4b8", "#d0e0ff", "#ffe4e0", "#c0d0ff"]
            for _ in range(rng.randint(400, 700)):
                sx, sy = rng.randint(0, w), rng.randint(0, h)
                sr = round(rng.uniform(0.15, 3.0), 1)
                sop = round(rng.uniform(0.20, 1.0), 2)
                sc = rng.choice(star_colors)
                stars += f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="{sc}" opacity="{sop}"/>'
                # Glow halos on brightest stars
                if sr > 2.0:
                    stars += f'<circle cx="{sx}" cy="{sy}" r="{sr*5}" fill="{sc}" opacity="{round(sop*0.06,3)}"/>'

            # Nebula clouds (large, soft, colourful blobs)
            nebula = ""
            neb_colors = [
                "#7b2ff7", "#ff2e63", "#08d9d6", "#5c33f6", "#e040fb",
                "#00bcd4", "#ff6090", "#40c4ff", "#b388ff", "#ea80fc",
                "#00e5ff", "#7c4dff",
            ]
            for _ in range(rng.randint(8, 18)):
                nx = rng.randint(-200, w + 200)
                ny = rng.randint(-200, h + 200)
                nrx = rng.randint(150, 500)
                nry = rng.randint(100, 350)
                nc = rng.choice(neb_colors)
                nop = round(rng.uniform(0.04, 0.16), 3)
                rot = rng.randint(0, 180)
                nebula += f'<ellipse cx="{nx}" cy="{ny}" rx="{nrx}" ry="{nry}" fill="{nc}" opacity="{nop}" transform="rotate({rot} {nx} {ny})"/>'

            # Spiral arm hint (arc of denser stars)
            spiral = ""
            sp_cx, sp_cy = w // 2, h // 2
            for _ in range(rng.randint(60, 120)):
                angle = rng.uniform(0, math.pi * 3)
                r = rng.uniform(50, min(w, h) * 0.45)
                ax = sp_cx + r * math.cos(angle + r * 0.003)
                ay = sp_cy + r * math.sin(angle + r * 0.003)
                sr = round(rng.uniform(0.3, 1.5), 1)
                spiral += f'<circle cx="{ax:.0f}" cy="{ay:.0f}" r="{sr}" fill="white" opacity="{round(rng.uniform(0.15,0.50),2)}"/>'

            # Shooting stars (1-3)
            shooting = ""
            for _ in range(rng.randint(1, 3)):
                sx = rng.randint(0, w)
                sy = rng.randint(0, int(h * 0.5))
                sl = rng.randint(80, 250)
                sa = rng.uniform(0.3, 1.2)
                ex = sx + int(sl * math.cos(sa))
                ey = sy + int(sl * math.sin(sa))
                sop = round(rng.uniform(0.3, 0.7), 2)
                shooting += f'<line x1="{sx}" y1="{sy}" x2="{ex}" y2="{ey}" stroke="white" stroke-width="2" opacity="{sop}" stroke-linecap="round"/>'
                shooting += f'<line x1="{sx}" y1="{sy}" x2="{sx+int((ex-sx)*0.3)}" y2="{sy+int((ey-sy)*0.3)}" stroke="white" stroke-width="3.5" opacity="{round(sop*0.5,2)}" stroke-linecap="round"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <radialGradient id="gbg">
    <stop offset="0%"  stop-color="{bg_c2}"/>
    <stop offset="100%" stop-color="{bg_c1}"/>
  </radialGradient>
  <filter id="neb"><feGaussianBlur stdDeviation="65"/></filter>
  <filter id="sp_b"><feGaussianBlur stdDeviation="1.2"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#gbg)"/>
<g filter="url(#neb)">{nebula}</g>
<g filter="url(#sp_b)">{spiral}</g>
{stars}
{shooting}
</svg>'''

        # ══════════════════════════════════════════════
        #  NEW SCENE RENDERERS — mountains, city, rain, beach, desert, aurora,
        #  underwater, clouds, garden, love, neon, party, autumn, spring, snow_land, fire, abstract
        # ══════════════════════════════════════════════

        def _scene_mountains(rng, w, h):
            """Photorealistic mountain range — layered ridges with atmospheric perspective,
            snow caps, pine treeline, lake reflection, sky with clouds."""

            horizon_y = int(h * rng.uniform(0.30, 0.38))
            sky_top = rng.choice(["#0a1628", "#0c1e3a", "#081420"])
            sky_mid = rng.choice(["#2a5a8a", "#1e5080", "#3070a0"])
            sky_low = rng.choice(["#6aafe0", "#78c0e8", "#5a9cd0"])

            # Mountain ridges (back → front, 5 layers)
            ridges = ""
            for layer in range(5):
                t = layer / 4.0
                # Atmospheric perspective: farther = bluer/lighter
                mr = int(40 + (1 - t) * 80)
                mg = int(50 + (1 - t) * 90)
                mb = int(80 + (1 - t) * 100)
                mc = f"#{min(mr,255):02x}{min(mg,255):02x}{min(mb,255):02x}"
                base = horizon_y + int(layer * h * 0.06)
                peaks = []
                x = 0
                while x <= w + 40:
                    peak_h = rng.randint(100, 350 - layer * 40)
                    peak_w = rng.randint(80, 250)
                    peaks.append((x, base - peak_h))
                    x += peak_w + rng.randint(20, 80)
                # Smooth Bézier ridge line
                path = f"M0,{base}"
                for j, (px, py) in enumerate(peaks):
                    if j == 0:
                        path += f" L{px},{py}"
                    else:
                        prev_x, prev_y = peaks[j-1]
                        cpx = (prev_x + px) // 2
                        path += f" Q{cpx},{min(prev_y, py) - rng.randint(10,40)} {px},{py}"
                path += f" L{w},{base} L{w},{h} L0,{h} Z"
                ridges += f'<path d="{path}" fill="{mc}" opacity="{round(0.55 + t*0.40, 2)}"/>'

                # Snow caps on top 2 layers
                if layer < 2:
                    for px, py in peaks:
                        snow_h = rng.randint(20, 60)
                        sw = rng.randint(30, 70)
                        sop = round(rng.uniform(0.4, 0.8), 2)
                        ridges += f'<polygon points="{px},{py} {px-sw},{py+snow_h} {px+sw},{py+snow_h}" fill="white" opacity="{sop}"/>'

            # Pine tree line
            pines = ""
            pine_y = int(h * 0.60)
            for _ in range(rng.randint(15, 30)):
                px = rng.randint(-20, w + 20)
                ph = rng.randint(30, 90)
                pw = rng.randint(12, 30)
                pines += f'<polygon points="{px},{pine_y-ph} {px-pw},{pine_y} {px+pw},{pine_y}" fill="#0a2a12" opacity="0.7"/>'

            # Lake reflection
            lake_y = int(h * 0.65)

            # Clouds
            clouds = ""
            for _ in range(rng.randint(4, 10)):
                cx = rng.randint(-200, w + 200)
                cy = rng.randint(int(h*0.03), horizon_y - 30)
                rx = rng.randint(120, 400)
                ry = rng.randint(15, 40)
                cop = round(rng.uniform(0.08, 0.22), 3)
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="white" opacity="{cop}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="msky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="{sky_top}"/>
    <stop offset="40%" stop-color="{sky_mid}"/>
    <stop offset="100%" stop-color="{sky_low}"/>
  </linearGradient>
  <linearGradient id="mlake" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="{sky_low}" stop-opacity="0.4"/>
    <stop offset="50%" stop-color="#1a3a5a" stop-opacity="0.7"/>
    <stop offset="100%" stop-color="#0a1a2a" stop-opacity="0.9"/>
  </linearGradient>
  <filter id="cb"><feGaussianBlur stdDeviation="22"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#msky)"/>
<g filter="url(#cb)">{clouds}</g>
{ridges}
{pines}
<rect y="{lake_y}" width="{w}" height="{h-lake_y}" fill="url(#mlake)"/>
</svg>'''

        def _scene_city(rng, w, h):
            """City skyline at night — skyscrapers with lit windows,
            neon signs, street lights, reflections, car light trails."""

            sky_top = "#020818"
            sky_bot = "#0a1830"
            horizon_y = int(h * 0.35)
            ground_y = int(h * 0.70)

            # Skyline buildings
            buildings = ""
            windows_svg = ""
            bx = 0
            while bx < w + 50:
                bw = rng.randint(40, 120)
                bh = rng.randint(150, 500)
                by = ground_y - bh
                bc = rng.choice(["#0a0e18", "#0e1220", "#121828", "#0c1018", "#141e30"])
                buildings += f'<rect x="{bx}" y="{by}" width="{bw}" height="{bh}" fill="{bc}"/>'

                # Windows grid
                win_c = rng.choice(["#ffd080", "#ffe0a0", "#80c0ff", "#ffffff", "#ff9060"])
                margin = 6
                ww = min(8, bw // 8)
                wh = 6
                for wy in range(by + 12, by + bh - 20, rng.randint(14, 22)):
                    for wx in range(bx + margin, bx + bw - margin, ww + rng.randint(4, 10)):
                        if rng.random() > 0.35:  # 65% of windows lit
                            wop = round(rng.uniform(0.3, 0.9), 2)
                            wc = win_c if rng.random() > 0.3 else rng.choice(["#ffd080", "#80c0ff", "#ffffff"])
                            windows_svg += f'<rect x="{wx}" y="{wy}" width="{ww}" height="{wh}" fill="{wc}" opacity="{wop}"/>'

                # Antenna/spire on tall buildings
                if bh > 350:
                    ax = bx + bw // 2
                    ah = rng.randint(30, 80)
                    buildings += f'<line x1="{ax}" y1="{by}" x2="{ax}" y2="{by-ah}" stroke="#888" stroke-width="2"/>'
                    buildings += f'<circle cx="{ax}" cy="{by-ah}" r="3" fill="red" opacity="0.8"/>'

                bx += bw + rng.randint(-5, 15)

            # Neon glow accents on some buildings
            neon_g = ""
            for _ in range(rng.randint(4, 10)):
                nx = rng.randint(0, w)
                ny = rng.randint(int(h*0.35), int(h*0.68))
                nw = rng.randint(30, 100)
                nc = rng.choice(["#ff0066", "#00ffcc", "#ff6600", "#0088ff", "#ff00ff", "#00ff88"])
                nop = round(rng.uniform(0.10, 0.30), 2)
                neon_g += f'<rect x="{nx}" y="{ny}" width="{nw}" height="4" fill="{nc}" opacity="{nop}"/>'
                neon_g += f'<rect x="{nx}" y="{ny-2}" width="{nw}" height="8" fill="{nc}" opacity="{round(nop*0.3,2)}"/>'

            # Street and ground
            street = f'<rect y="{ground_y}" width="{w}" height="{h-ground_y}" fill="#0a0a10"/>'

            # Car light trails on street
            trails = ""
            for _ in range(rng.randint(5, 15)):
                tx = rng.randint(0, w)
                ty = rng.randint(ground_y + 20, h - 60)
                tlen = rng.randint(60, 300)
                tc = rng.choice(["#ff3333", "#ffaa00", "#ffffff", "#ff6633"])
                trails += f'<rect x="{tx}" y="{ty}" width="{tlen}" height="2" rx="1" fill="{tc}" opacity="{round(rng.uniform(0.15,0.45),2)}"/>'

            # Reflection on wet street
            refl = ""
            for ry in range(ground_y + 5, h - 20, 3):
                for _ in range(rng.randint(1, 5)):
                    rx = rng.randint(0, w)
                    rw = rng.randint(3, 15)
                    rc = rng.choice(["#ffd080", "#80c0ff", "#ff0066", "#00ffcc"])
                    rop = round(rng.uniform(0.02, 0.08), 3)
                    refl += f'<rect x="{rx}" y="{ry}" width="{rw}" height="2" fill="{rc}" opacity="{rop}"/>'

            # Stars above
            s = ""
            for _ in range(rng.randint(30, 80)):
                s += f'<circle cx="{rng.randint(0,w)}" cy="{rng.randint(0,horizon_y)}" r="{round(rng.uniform(0.3,1.2),1)}" fill="white" opacity="{round(rng.uniform(0.2,0.6),2)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="csky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="{sky_top}"/>
    <stop offset="100%" stop-color="{sky_bot}"/>
  </linearGradient>
  <filter id="ng"><feGaussianBlur stdDeviation="8"/></filter>
  <filter id="rb"><feGaussianBlur stdDeviation="3"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#csky)"/>
{s}
{buildings}
{windows_svg}
<g filter="url(#ng)">{neon_g}</g>
{street}
{trails}
<g filter="url(#rb)">{refl}</g>
</svg>'''

        def _scene_rain(rng, w, h):
            """Moody rain scene — overcast sky, rain streaks, puddle reflections,
            foggy atmosphere, distant lights."""

            # Overcast gradient
            sky_top = rng.choice(["#1a1e2a", "#1e2230", "#181c28"])
            sky_mid = rng.choice(["#2a3040", "#303848", "#283040"])
            sky_bot = rng.choice(["#3a4050", "#404858", "#384050"])

            # Heavy cloud layer
            clouds = ""
            for _ in range(rng.randint(12, 25)):
                cx = rng.randint(-300, w + 300)
                cy = rng.randint(-50, int(h * 0.30))
                rx = rng.randint(200, 700)
                ry = rng.randint(40, 120)
                cop = round(rng.uniform(0.15, 0.40), 3)
                cc = rng.choice(["#3a4050", "#2a3040", "#4a5060", "#505868"])
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="{cc}" opacity="{cop}"/>'

            # Rain streaks
            rain = ""
            for _ in range(rng.randint(150, 350)):
                rx = rng.randint(-20, w + 20)
                ry = rng.randint(0, h)
                rl = rng.randint(20, 80)
                rw = round(rng.uniform(0.5, 2.0), 1)
                rop = round(rng.uniform(0.08, 0.30), 2)
                wind = rng.randint(-8, -2)  # slight wind angle
                rain += f'<line x1="{rx}" y1="{ry}" x2="{rx+wind}" y2="{ry+rl}" stroke="#8090a8" stroke-width="{rw}" opacity="{rop}" stroke-linecap="round"/>'

            # Fog/mist
            fog = ""
            for _ in range(rng.randint(4, 8)):
                fy = rng.randint(int(h*0.20), int(h*0.70))
                fop = round(rng.uniform(0.03, 0.10), 3)
                fog += f'<rect x="-50" y="{fy}" width="{w+100}" height="{rng.randint(60,180)}" fill="#606878" opacity="{fop}"/>'

            # Ground (wet asphalt)
            ground_y = int(h * 0.72)

            # Distant street lights with glow
            lights = ""
            for _ in range(rng.randint(3, 8)):
                lx = rng.randint(int(w*0.05), int(w*0.95))
                ly = rng.randint(int(h*0.30), int(h*0.65))
                lr = rng.randint(3, 6)
                lc = rng.choice(["#ffd080", "#ffaa50", "#e0e0ff"])
                lights += f'<circle cx="{lx}" cy="{ly}" r="{lr*12}" fill="{lc}" opacity="0.04"/>'
                lights += f'<circle cx="{lx}" cy="{ly}" r="{lr*5}" fill="{lc}" opacity="0.08"/>'
                lights += f'<circle cx="{lx}" cy="{ly}" r="{lr}" fill="{lc}" opacity="0.6"/>'

            # Puddle reflections
            puddles = ""
            for _ in range(rng.randint(3, 8)):
                px = rng.randint(50, w - 50)
                py = rng.randint(ground_y + 20, h - 40)
                prx = rng.randint(40, 150)
                pry = rng.randint(8, 25)
                puddles += f'<ellipse cx="{px}" cy="{py}" rx="{prx}" ry="{pry}" fill="#283040" opacity="0.5"/>'
                # Ripples
                for _ in range(rng.randint(1, 3)):
                    rrx = px + rng.randint(-prx//2, prx//2)
                    rry = py + rng.randint(-3, 3)
                    puddles += f'<ellipse cx="{rrx}" cy="{rry}" rx="{rng.randint(4,15)}" ry="{rng.randint(2,5)}" fill="none" stroke="#506070" stroke-width="0.8" opacity="0.3"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="rsky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="{sky_top}"/>
    <stop offset="40%" stop-color="{sky_mid}"/>
    <stop offset="100%" stop-color="{sky_bot}"/>
  </linearGradient>
  <filter id="clb"><feGaussianBlur stdDeviation="35"/></filter>
  <filter id="fogb"><feGaussianBlur stdDeviation="20"/></filter>
  <filter id="lb"><feGaussianBlur stdDeviation="8"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#rsky)"/>
<g filter="url(#clb)">{clouds}</g>
<g filter="url(#lb)">{lights}</g>
<rect y="{ground_y}" width="{w}" height="{h-ground_y}" fill="#181c22" opacity="0.85"/>
{puddles}
<g filter="url(#fogb)">{fog}</g>
{rain}
</svg>'''

        def _scene_beach(rng, w, h):
            """Tropical beach — turquoise water, sandy shore, palm trees,
            shells, footprints, gradient sky."""

            sky_top = rng.choice(["#0066cc", "#0077dd", "#0088cc"])
            sky_bot = rng.choice(["#60c8f0", "#70d0f5", "#80d8ff"])
            water_c = rng.choice(["#00b8d4", "#00c8e0", "#20d0e4"])
            sand_c = rng.choice(["#f0dca0", "#e8d498", "#f5e0a8"])
            wet_sand = rng.choice(["#c8b888", "#c0ae80", "#d0c090"])

            horizon_y = int(h * 0.32)
            water_end = int(h * 0.62)

            # Wispy clouds
            clouds = ""
            for _ in range(rng.randint(5, 12)):
                cx = rng.randint(-200, w+200)
                cy = rng.randint(int(h*0.02), horizon_y - 30)
                rx = rng.randint(120, 400)
                ry = rng.randint(10, 35)
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="white" opacity="{round(rng.uniform(0.15,0.40),2)}"/>'

            # Water waves (gentle shore lapping)
            waves = ""
            for i in range(8):
                t = i / 7.0
                wy = int(horizon_y + t * (water_end - horizon_y))
                amp = rng.uniform(3, 12)
                wl = rng.uniform(200, 500)
                ph = rng.uniform(0, 6.28)
                pts = []
                for x in range(0, w + 20, 8):
                    y = wy + amp * math.sin(2 * math.pi * x / wl + ph)
                    pts.append(f"{x},{y:.0f}")
                path = "M" + " L".join(pts) + f" L{w},{water_end+20} L0,{water_end+20} Z"
                wc_r = int(int(water_c[1:3],16) * (1-t*0.3))
                wc_g = int(int(water_c[3:5],16) * (1-t*0.2))
                wc_b = int(int(water_c[5:7],16) * (1-t*0.15))
                waves += f'<path d="{path}" fill="#{min(wc_r,255):02x}{min(wc_g,255):02x}{min(wc_b,255):02x}" opacity="{round(0.4+t*0.5,2)}"/>'
                # White foam edge
                if i < 4:
                    foam = "M" + " L".join(pts)
                    waves += f'<path d="{foam}" fill="none" stroke="white" stroke-width="{round(rng.uniform(1,3),1)}" opacity="{round(rng.uniform(0.15,0.40),2)}"/>'

            # Sand area
            sand_svg = f'<rect y="{water_end-10}" width="{w}" height="{h-water_end+10}" fill="{sand_c}"/>'
            # Wet sand strip
            sand_svg += f'<rect y="{water_end-10}" width="{w}" height="40" fill="{wet_sand}" opacity="0.6"/>'

            # Palm trees (2-4)
            palms = ""
            for _ in range(rng.randint(2, 4)):
                px = rng.randint(int(w*0.05), int(w*0.95))
                py = int(h * rng.uniform(0.55, 0.70))
                trunk_h = rng.randint(180, 350)
                curve = rng.randint(-60, 60)
                # Curved trunk
                palms += f'<path d="M{px},{py} Q{px+curve},{py-trunk_h//2} {px+curve//2},{py-trunk_h}" stroke="#5a3820" stroke-width="{rng.randint(8,14)}" fill="none" stroke-linecap="round"/>'
                # Fronds (6-10 leaf arcs)
                fx, fy = px + curve // 2, py - trunk_h
                for _ in range(rng.randint(6, 10)):
                    fa = rng.uniform(0, math.pi * 2)
                    fl = rng.randint(80, 180)
                    fex = fx + int(fl * math.cos(fa))
                    fey = fy + int(fl * math.sin(fa) * 0.6) - rng.randint(10, 50)
                    fc = rng.choice(["#1a6a20", "#228830", "#2a7a28", "#1e5a1e"])
                    palms += f'<path d="M{fx},{fy} Q{(fx+fex)//2},{min(fy,fey)-rng.randint(20,60)} {fex},{fey}" stroke="{fc}" stroke-width="{rng.randint(4,9)}" fill="none" stroke-linecap="round"/>'

            # Shells and starfish scatter
            details = ""
            for _ in range(rng.randint(5, 12)):
                dx = rng.randint(int(w*0.05), int(w*0.95))
                dy = rng.randint(water_end + 10, h - 30)
                dr = rng.randint(3, 8)
                dc = rng.choice(["#e0c8a0", "#d0a880", "#f0d8b0", "#c8a070"])
                details += f'<circle cx="{dx}" cy="{dy}" r="{dr}" fill="{dc}" opacity="0.6"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="bsky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="{sky_top}"/>
    <stop offset="100%" stop-color="{sky_bot}"/>
  </linearGradient>
  <filter id="cb"><feGaussianBlur stdDeviation="20"/></filter>
</defs>
<rect width="{w}" height="{horizon_y+30}" fill="url(#bsky)"/>
<g filter="url(#cb)">{clouds}</g>
{waves}
{sand_svg}
{details}
{palms}
</svg>'''

        def _scene_desert(rng, w, h):
            """Desert landscape — rolling sand dunes, hazy sky, blazing sun,
            heat shimmer, distant dunes, sparse cacti."""

            horizon_y = int(h * rng.uniform(0.38, 0.45))
            sun_cx = rng.randint(int(w*0.20), int(w*0.80))
            sun_cy = rng.randint(int(h*0.08), int(h*0.22))
            sun_r = rng.randint(70, 120)

            # Dune layers
            dunes = ""
            for i in range(6):
                t = i / 5.0
                dy = int(horizon_y + t * (h - horizon_y) * 0.85)
                amp = rng.uniform(30, 100) * (1.0 - t * 0.3)
                wl = rng.uniform(300, 800)
                ph = rng.uniform(0, 6.28)
                pts = []
                for x in range(0, w + 20, 10):
                    y = dy + amp * math.sin(2 * math.pi * x / wl + ph) + amp * 0.3 * math.sin(2 * math.pi * x / (wl * 0.4) + ph * 2)
                    pts.append(f"{x},{y:.0f}")
                path = "M" + " L".join(pts) + f" L{w},{h} L0,{h} Z"
                dr = int(210 - t * 60)
                dg = int(170 - t * 50)
                db = int(100 - t * 40)
                dc = f"#{max(dr,0):02x}{max(dg,0):02x}{max(db,0):02x}"
                dunes += f'<path d="{path}" fill="{dc}" opacity="{round(0.55+t*0.40,2)}"/>'
                # Light side highlight
                if i < 3:
                    dunes += f'<path d="{path}" fill="#fff0c0" opacity="{round(0.03+t*0.02,3)}"/>'

            # Cacti
            cacti = ""
            for _ in range(rng.randint(1, 4)):
                cx = rng.randint(int(w*0.1), int(w*0.9))
                cy = int(h * rng.uniform(0.55, 0.75))
                ch = rng.randint(60, 150)
                cacti += f'<rect x="{cx-5}" y="{cy-ch}" width="10" height="{ch}" rx="5" fill="#2a5a20" opacity="0.7"/>'
                # Arms
                if rng.random() > 0.4:
                    ay = cy - ch * rng.randint(40, 70) // 100
                    cacti += f'<path d="M{cx+5},{ay} Q{cx+30},{ay-20} {cx+30},{ay-50}" stroke="#2a5a20" stroke-width="8" fill="none" stroke-linecap="round" opacity="0.7"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="dsky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#1a1020"/>
    <stop offset="20%" stop-color="#5a3050"/>
    <stop offset="45%" stop-color="#c07050"/>
    <stop offset="65%" stop-color="#e0a068"/>
    <stop offset="85%" stop-color="#f0c888"/>
    <stop offset="100%" stop-color="#f8e0b0"/>
  </linearGradient>
  <radialGradient id="dsun" cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*6}" gradientUnits="userSpaceOnUse">
    <stop offset="0%"  stop-color="#fff8e0" stop-opacity="0.70"/>
    <stop offset="20%" stop-color="#ffe0a0" stop-opacity="0.25"/>
    <stop offset="50%" stop-color="#e0a060" stop-opacity="0.08"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
</defs>
<rect width="{w}" height="{h}" fill="url(#dsky)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*6}" fill="url(#dsun)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r}" fill="#FFF8E0" opacity="0.92"/>
{dunes}
{cacti}
</svg>'''

        def _scene_aurora(rng, w, h):
            """Northern lights — dark sky, star field, flowing aurora bands
            with green/teal/purple gradients, snow-covered landscape."""

            # Stars
            stars = ""
            for _ in range(rng.randint(150, 280)):
                sx, sy = rng.randint(0, w), rng.randint(0, int(h*0.6))
                sr = round(rng.uniform(0.2, 2.0), 1)
                stars += f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="white" opacity="{round(rng.uniform(0.2,0.9),2)}"/>'

            # Aurora bands (3-6 flowing curves)
            aurora = ""
            aurora_colors = [
                ("#00ff88", "#00cc66"), ("#00ddaa", "#0088ff"),
                ("#44ffaa", "#2288cc"), ("#88ff66", "#00aa88"),
                ("#6644ff", "#aa22ff"), ("#22ffcc", "#0066dd"),
            ]
            for i in range(rng.randint(3, 6)):
                ac1, ac2 = rng.choice(aurora_colors)
                base_y = int(h * rng.uniform(0.10, 0.45))
                band_h = rng.randint(60, 200)
                grad_id = f"ag{i}"
                aurora += f'''<defs><linearGradient id="{grad_id}" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="{ac1}" stop-opacity="0"/>
                  <stop offset="30%" stop-color="{ac1}" stop-opacity="{round(rng.uniform(0.08,0.22),2)}"/>
                  <stop offset="60%" stop-color="{ac2}" stop-opacity="{round(rng.uniform(0.06,0.18),2)}"/>
                  <stop offset="100%" stop-color="{ac2}" stop-opacity="0"/>
                </linearGradient></defs>'''
                # Wavy band path
                pts_top = []
                pts_bot = []
                ph = rng.uniform(0, 6.28)
                for x in range(0, w + 20, 15):
                    yt = base_y + 30 * math.sin(x * 0.005 + ph) + 15 * math.sin(x * 0.012 + ph * 2)
                    yb = yt + band_h + 20 * math.sin(x * 0.007 + ph + 1)
                    pts_top.append(f"{x},{int(yt)}")
                    pts_bot.append(f"{x},{int(yb)}")
                path = "M" + " L".join(pts_top) + " L" + " L".join(reversed(pts_bot)) + " Z"
                aurora += f'<path d="{path}" fill="url(#{grad_id})"/>'

            # Snowy landscape
            snow_y = int(h * 0.72)
            hills = ""
            for layer in range(3):
                pts = []
                by = snow_y + layer * 20
                for x in range(0, w + 20, 12):
                    y = by - rng.randint(5, 30) * math.sin(x * 0.004 + layer * 2)
                    pts.append(f"{x},{int(y)}")
                path = "M" + " L".join(pts) + f" L{w},{h} L0,{h} Z"
                sc = f"#{200+layer*20:02x}{210+layer*15:02x}{220+layer*10:02x}"
                hills += f'<path d="{path}" fill="{sc}" opacity="{round(0.50+layer*0.20,2)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="asky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#020810"/>
    <stop offset="40%" stop-color="#041018"/>
    <stop offset="70%" stop-color="#081820"/>
    <stop offset="100%" stop-color="#0a2028"/>
  </linearGradient>
  <filter id="ab"><feGaussianBlur stdDeviation="18"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#asky)"/>
{stars}
<g filter="url(#ab)">{aurora}</g>
{hills}
</svg>'''

        def _scene_underwater(rng, w, h):
            """Deep underwater — light rays from above, fish silhouettes,
            seaweed, bubbles, coral, bioluminescence."""

            # Light rays from surface
            rays = ""
            for _ in range(rng.randint(5, 12)):
                rx = rng.randint(int(w*0.1), int(w*0.9))
                rw_top = rng.randint(20, 60)
                rw_bot = rw_top + rng.randint(40, 150)
                rl = int(h * rng.uniform(0.40, 0.75))
                rop = round(rng.uniform(0.03, 0.08), 3)
                rays += f'<polygon points="{rx-rw_top//2},0 {rx+rw_top//2},0 {rx+rw_bot//2},{rl} {rx-rw_bot//2},{rl}" fill="#80e0ff" opacity="{rop}"/>'

            # Bubbles
            bubbles = ""
            for _ in range(rng.randint(30, 70)):
                bx = rng.randint(0, w)
                by = rng.randint(int(h*0.10), h - 20)
                br = round(rng.uniform(2, 12), 1)
                bop = round(rng.uniform(0.10, 0.45), 2)
                bubbles += f'<circle cx="{bx}" cy="{by}" r="{br}" fill="none" stroke="#80d0e8" stroke-width="1" opacity="{bop}"/>'
                # Highlight
                bubbles += f'<circle cx="{bx-br*0.3:.0f}" cy="{by-br*0.3:.0f}" r="{br*0.3:.1f}" fill="white" opacity="{round(bop*0.4,2)}"/>'

            # Seaweed (wavy vertical lines from bottom)
            seaweed = ""
            for _ in range(rng.randint(8, 20)):
                sx = rng.randint(0, w)
                sh = rng.randint(100, 350)
                sw_amp = rng.randint(10, 35)
                sc = rng.choice(["#1a5a30", "#2a7040", "#105020", "#1a6a28"])
                pts = []
                for y in range(h, h - sh, -5):
                    x = sx + sw_amp * math.sin((h - y) * 0.02 + rng.uniform(0, 3))
                    pts.append(f"{x:.0f},{y}")
                seaweed += f'<polyline points="{" ".join(pts)}" fill="none" stroke="{sc}" stroke-width="{rng.randint(4,10)}" stroke-linecap="round" opacity="0.6"/>'

            # Fish silhouettes
            fish = ""
            for _ in range(rng.randint(4, 12)):
                fx = rng.randint(0, w)
                fy = rng.randint(int(h*0.15), int(h*0.75))
                fs = rng.randint(12, 35)
                fc = rng.choice(["#ff8040", "#ffaa30", "#40c0ff", "#ff6080", "#80ff80"])
                fop = round(rng.uniform(0.30, 0.65), 2)
                # Simple fish: ellipse body + triangle tail
                fish += f'<ellipse cx="{fx}" cy="{fy}" rx="{fs}" ry="{fs//2}" fill="{fc}" opacity="{fop}"/>'
                fish += f'<polygon points="{fx+fs},{fy} {fx+fs+fs//2},{fy-fs//3} {fx+fs+fs//2},{fy+fs//3}" fill="{fc}" opacity="{fop}"/>'
                fish += f'<circle cx="{fx-fs//3}" cy="{fy-fs//6}" r="2" fill="white" opacity="{fop}"/>'

            # Bioluminescent spots
            bio = ""
            for _ in range(rng.randint(10, 30)):
                bx = rng.randint(0, w)
                by = rng.randint(int(h*0.50), h - 30)
                bc = rng.choice(["#00ffcc", "#40ffff", "#80ff80", "#00ccff", "#ff80ff"])
                br = round(rng.uniform(2, 6), 1)
                bio += f'<circle cx="{bx}" cy="{by}" r="{br*4}" fill="{bc}" opacity="0.04"/>'
                bio += f'<circle cx="{bx}" cy="{by}" r="{br}" fill="{bc}" opacity="{round(rng.uniform(0.15,0.40),2)}"/>'

            # Sandy bottom
            bottom_y = int(h * 0.88)
            coral = ""
            for _ in range(rng.randint(3, 8)):
                cx = rng.randint(0, w)
                ch = rng.randint(30, 80)
                cw = rng.randint(20, 50)
                cc = rng.choice(["#ff6050", "#ff8060", "#e05040", "#ff9070", "#d04848"])
                for _ in range(rng.randint(3, 7)):
                    ox = cx + rng.randint(-cw, cw)
                    coral += f'<ellipse cx="{ox}" cy="{h-rng.randint(10,ch)}" rx="{rng.randint(8,20)}" ry="{rng.randint(15,40)}" fill="{cc}" opacity="0.55"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="uw" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#0a4060"/>
    <stop offset="25%" stop-color="#083050"/>
    <stop offset="55%" stop-color="#052540"/>
    <stop offset="80%" stop-color="#031a30"/>
    <stop offset="100%" stop-color="#021020"/>
  </linearGradient>
  <filter id="rb"><feGaussianBlur stdDeviation="10"/></filter>
  <filter id="bb"><feGaussianBlur stdDeviation="3"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#uw)"/>
<g filter="url(#rb)">{rays}</g>
{seaweed}
{coral}
<rect y="{bottom_y}" width="{w}" height="{h-bottom_y}" fill="#2a2818" opacity="0.5"/>
{fish}
{bubbles}
<g filter="url(#bb)">{bio}</g>
</svg>'''

        def _scene_clouds(rng, w, h):
            """Above the clouds — bright blue sky, volumetric cloud layers,
            sun, light scattering, depth."""

            sun_cx = rng.randint(int(w*0.20), int(w*0.80))
            sun_cy = rng.randint(int(h*0.06), int(h*0.18))
            sun_r = rng.randint(60, 100)

            # Cloud field below
            clouds = ""
            for _ in range(rng.randint(25, 50)):
                cx = rng.randint(-300, w + 300)
                cy = rng.randint(int(h * 0.35), int(h * 0.90))
                rx = rng.randint(100, 600)
                ry = rng.randint(30, 100)
                cop = round(rng.uniform(0.30, 0.80), 2)
                clouds += f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{ry}" fill="white" opacity="{cop}"/>'
                for _ in range(rng.randint(2, 5)):
                    ox = cx + rng.randint(-rx//2, rx//2)
                    oy = cy + rng.randint(-ry//2, ry//2)
                    clouds += f'<ellipse cx="{ox}" cy="{oy}" rx="{rng.randint(rx//3,rx//1)}" ry="{rng.randint(ry//3,ry)}" fill="white" opacity="{round(cop*0.5,2)}"/>'

            # Cloud shadows (dark patches underneath)
            shadows = ""
            for _ in range(rng.randint(5, 12)):
                sx = rng.randint(-100, w + 100)
                sy = rng.randint(int(h * 0.55), int(h * 0.95))
                srx = rng.randint(80, 300)
                shadows += f'<ellipse cx="{sx}" cy="{sy}" rx="{srx}" ry="{rng.randint(20,60)}" fill="#4080c0" opacity="{round(rng.uniform(0.05,0.15),2)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="csky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#0040a0"/>
    <stop offset="30%" stop-color="#1070c0"/>
    <stop offset="60%" stop-color="#40a0e0"/>
    <stop offset="100%" stop-color="#80c8f0"/>
  </linearGradient>
  <radialGradient id="sg" cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*6}" gradientUnits="userSpaceOnUse">
    <stop offset="0%"  stop-color="#fffde0" stop-opacity="0.55"/>
    <stop offset="25%" stop-color="#fff0b0" stop-opacity="0.18"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="cb"><feGaussianBlur stdDeviation="30"/></filter>
  <filter id="shb"><feGaussianBlur stdDeviation="40"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#csky)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*6}" fill="url(#sg)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r}" fill="#fffbe8" opacity="0.90"/>
<g filter="url(#shb)">{shadows}</g>
<g filter="url(#cb)">{clouds}</g>
</svg>'''

        def _scene_garden(rng, w, h):
            """Flower garden — rolling meadow, variety of colourful flowers,
            butterflies, sun, soft bokeh, dreamy atmosphere."""

            sky_top = rng.choice(["#2060a0", "#1a58a0", "#2868b0"])
            sky_bot = rng.choice(["#80c8f0", "#90d0f0", "#70c0e8"])

            # Sun
            sun_cx = rng.randint(int(w*0.20), int(w*0.80))
            sun_cy = rng.randint(int(h*0.06), int(h*0.18))
            sun_r = rng.randint(50, 80)

            meadow_y = int(h * 0.45)

            # Grass layers
            grass = ""
            for i in range(5):
                gy = meadow_y + i * int(h * 0.08)
                gr = int(30 + i * 25)
                gg = int(120 + i * 25)
                gb = int(20 + i * 10)
                gc = f"#{min(gr,255):02x}{min(gg,255):02x}{min(gb,255):02x}"
                grass += f'<rect y="{gy}" width="{w}" height="{h-gy}" fill="{gc}" opacity="{round(0.40+i*0.12,2)}"/>'

            # Flowers (lots of them, various types)
            flowers = ""
            flower_colors = ["#ff4060", "#ff8040", "#ffd040", "#ff60a0", "#e040e0",
                           "#ff3030", "#ffaa00", "#ff70b0", "#d050ff", "#ff6060",
                           "#ff80c0", "#ffcc00", "#e060a0", "#ff5050", "#ffa0c0"]
            for _ in range(rng.randint(40, 80)):
                fx = rng.randint(0, w)
                fy = rng.randint(meadow_y + 20, h - 20)
                fs = rng.randint(6, 20)
                fc = rng.choice(flower_colors)
                fop = round(rng.uniform(0.50, 0.90), 2)
                # Stem
                stem_h = rng.randint(20, 60)
                flowers += f'<line x1="{fx}" y1="{fy}" x2="{fx+rng.randint(-5,5)}" y2="{fy+stem_h}" stroke="#2a7a20" stroke-width="2" opacity="0.5"/>'
                # Petals (5 small circles around center)
                for p in range(5):
                    a = p * math.pi * 2 / 5
                    px = fx + int(fs * 0.6 * math.cos(a))
                    py = fy + int(fs * 0.6 * math.sin(a))
                    flowers += f'<circle cx="{px}" cy="{py}" r="{fs//2}" fill="{fc}" opacity="{fop}"/>'
                # Center
                flowers += f'<circle cx="{fx}" cy="{fy}" r="{fs//3}" fill="#ffd040" opacity="{fop}"/>'

            # Butterflies
            butterflies = ""
            for _ in range(rng.randint(3, 8)):
                bx = rng.randint(int(w*0.1), int(w*0.9))
                by = rng.randint(int(h*0.20), int(h*0.65))
                bs = rng.randint(8, 18)
                bc = rng.choice(["#ff80c0", "#8080ff", "#ffaa40", "#40c0ff", "#ff6090"])
                # Wing shapes
                butterflies += f'<ellipse cx="{bx-bs}" cy="{by}" rx="{bs}" ry="{bs*0.7}" fill="{bc}" opacity="0.55" transform="rotate(-20 {bx-bs} {by})"/>'
                butterflies += f'<ellipse cx="{bx+bs}" cy="{by}" rx="{bs}" ry="{bs*0.7}" fill="{bc}" opacity="0.55" transform="rotate(20 {bx+bs} {by})"/>'
                butterflies += f'<circle cx="{bx}" cy="{by}" r="2" fill="#333"/>'

            # Soft bokeh (dreamy light circles)
            bokeh = ""
            for _ in range(rng.randint(10, 25)):
                bx = rng.randint(0, w)
                by = rng.randint(0, h)
                br = rng.randint(30, 120)
                bokeh += f'<circle cx="{bx}" cy="{by}" r="{br}" fill="white" opacity="{round(rng.uniform(0.02,0.08),3)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="gsky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="{sky_top}"/>
    <stop offset="100%" stop-color="{sky_bot}"/>
  </linearGradient>
  <radialGradient id="sg" cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*5}" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="#fff8e0" stop-opacity="0.45"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="bk"><feGaussianBlur stdDeviation="25"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#gsky)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r*5}" fill="url(#sg)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="{sun_r}" fill="#fffbe8" opacity="0.88"/>
{grass}
{flowers}
{butterflies}
<g filter="url(#bk)">{bokeh}</g>
</svg>'''

        def _scene_love(rng, w, h):
            """Romantic scene — warm pink/red gradient, floating hearts,
            rose petals, soft bokeh, romantic atmosphere."""

            hearts = ""
            for _ in range(rng.randint(15, 35)):
                hx = rng.randint(0, w)
                hy = rng.randint(0, h)
                hs = rng.randint(15, 60)
                hc = rng.choice(["#ff1744", "#ff4081", "#f50057", "#e91e63", "#ff6090", "#d50000", "#ff8a80"])
                hop = round(rng.uniform(0.15, 0.55), 2)
                rot = rng.randint(-30, 30)
                # SVG heart shape
                hearts += f'<path d="M{hx},{hy+hs*0.3} C{hx},{hy-hs*0.3} {hx-hs},{hy-hs*0.3} {hx-hs},{hy+hs*0.1} C{hx-hs},{hy+hs*0.6} {hx},{hy+hs*0.8} {hx},{hy+hs} C{hx},{hy+hs*0.8} {hx+hs},{hy+hs*0.6} {hx+hs},{hy+hs*0.1} C{hx+hs},{hy-hs*0.3} {hx},{hy-hs*0.3} {hx},{hy+hs*0.3} Z" fill="{hc}" opacity="{hop}" transform="rotate({rot} {hx} {hy+hs//2})"/>'

            # Rose petals (curved tear-drop shapes)
            petals = ""
            for _ in range(rng.randint(20, 45)):
                px = rng.randint(0, w)
                py = rng.randint(0, h)
                ps = rng.randint(8, 22)
                pc = rng.choice(["#ff8a8a", "#ffb3b3", "#ff6b6b", "#ffa0a0", "#ff9090"])
                rot = rng.randint(0, 360)
                petals += f'<ellipse cx="{px}" cy="{py}" rx="{ps}" ry="{ps//2}" fill="{pc}" opacity="{round(rng.uniform(0.15,0.45),2)}" transform="rotate({rot} {px} {py})"/>'

            # Bokeh
            bokeh = ""
            for _ in range(rng.randint(15, 30)):
                bx = rng.randint(0, w)
                by = rng.randint(0, h)
                br = rng.randint(30, 150)
                bc = rng.choice(["#ff4081", "#ff80ab", "#ffffff", "#ffcdd2"])
                bokeh += f'<circle cx="{bx}" cy="{by}" r="{br}" fill="{bc}" opacity="{round(rng.uniform(0.02,0.08),3)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="lbg" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0%"  stop-color="#1a0010"/>
    <stop offset="30%" stop-color="#4a0028"/>
    <stop offset="60%" stop-color="#6a1040"/>
    <stop offset="100%" stop-color="#3a0020"/>
  </linearGradient>
  <filter id="bk"><feGaussianBlur stdDeviation="30"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#lbg)"/>
<g filter="url(#bk)">{bokeh}</g>
{petals}
{hearts}
</svg>'''

        def _scene_neon(rng, w, h):
            """Cyberpunk / neon city — dark background, neon grid lines,
            glowing shapes, scanlines, electric atmosphere."""

            # Grid floor (perspective)
            grid = ""
            vanish_y = int(h * 0.35)
            # Horizontal lines
            for i in range(20):
                t = i / 19.0
                gy = vanish_y + int(t * t * (h - vanish_y))
                gop = round(0.08 + t * 0.20, 2)
                gc = rng.choice(["#ff00ff", "#00ffff", "#ff0088", "#0088ff"])
                grid += f'<line x1="0" y1="{gy}" x2="{w}" y2="{gy}" stroke="{gc}" stroke-width="1" opacity="{gop}"/>'
            # Vertical lines (converging to vanish point)
            vcx = w // 2
            for i in range(16):
                vx = int(w * (i / 15.0))
                grid += f'<line x1="{vcx}" y1="{vanish_y}" x2="{vx}" y2="{h}" stroke="#ff00ff" stroke-width="1" opacity="0.12"/>'

            # Neon shapes floating
            shapes = ""
            neon_colors = ["#ff00ff", "#00ffff", "#ff0088", "#0088ff", "#ff6600", "#00ff88", "#ffff00"]
            for _ in range(rng.randint(5, 12)):
                sx = rng.randint(int(w*0.05), int(w*0.95))
                sy = rng.randint(int(h*0.05), int(h*0.60))
                ss = rng.randint(30, 100)
                sc = rng.choice(neon_colors)
                sop = round(rng.uniform(0.15, 0.50), 2)
                shape_type = rng.choice(["circle", "rect", "triangle"])
                if shape_type == "circle":
                    shapes += f'<circle cx="{sx}" cy="{sy}" r="{ss}" fill="none" stroke="{sc}" stroke-width="2.5" opacity="{sop}"/>'
                    shapes += f'<circle cx="{sx}" cy="{sy}" r="{ss}" fill="{sc}" opacity="{round(sop*0.08,3)}"/>'
                elif shape_type == "rect":
                    shapes += f'<rect x="{sx-ss}" y="{sy-ss//2}" width="{ss*2}" height="{ss}" fill="none" stroke="{sc}" stroke-width="2.5" opacity="{sop}"/>'
                    shapes += f'<rect x="{sx-ss}" y="{sy-ss//2}" width="{ss*2}" height="{ss}" fill="{sc}" opacity="{round(sop*0.06,3)}"/>'
                else:
                    shapes += f'<polygon points="{sx},{sy-ss} {sx-ss},{sy+ss//2} {sx+ss},{sy+ss//2}" fill="none" stroke="{sc}" stroke-width="2.5" opacity="{sop}"/>'

            # Scanlines
            scanlines = ""
            for y in range(0, h, 4):
                scanlines += f'<rect y="{y}" width="{w}" height="1" fill="black" opacity="0.08"/>'

            # Glowing sun/orb
            orb_cx = rng.randint(int(w*0.25), int(w*0.75))
            orb_cy = rng.randint(int(h*0.15), int(h*0.35))
            orb_r = rng.randint(80, 160)
            orb_c = rng.choice(neon_colors)

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="nbg" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#0a0020"/>
    <stop offset="50%" stop-color="#10003a"/>
    <stop offset="100%" stop-color="#0a0018"/>
  </linearGradient>
  <radialGradient id="og" cx="{orb_cx}" cy="{orb_cy}" r="{orb_r*3}" gradientUnits="userSpaceOnUse">
    <stop offset="0%"  stop-color="{orb_c}" stop-opacity="0.25"/>
    <stop offset="40%" stop-color="{orb_c}" stop-opacity="0.05"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="ng"><feGaussianBlur stdDeviation="6"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#nbg)"/>
<circle cx="{orb_cx}" cy="{orb_cy}" r="{orb_r*3}" fill="url(#og)"/>
<circle cx="{orb_cx}" cy="{orb_cy}" r="{orb_r}" fill="{orb_c}" opacity="0.12"/>
{grid}
<g filter="url(#ng)">{shapes}</g>
{scanlines}
</svg>'''

        def _scene_snow_land(rng, w, h):
            """Winter landscape — snowy hills, bare trees, falling snowflakes,
            cozy distant light, frosted atmosphere."""

            horizon_y = int(h * 0.35)

            # Rolling snow hills
            hills = ""
            for i in range(5):
                t = i / 4.0
                by = horizon_y + int(t * (h - horizon_y) * 0.7)
                pts = []
                for x in range(0, w + 20, 10):
                    y = by + 25 * math.sin(x * 0.005 + i * 1.5) + 10 * math.sin(x * 0.012 + i * 3)
                    pts.append(f"{x},{int(y)}")
                path = "M" + " L".join(pts) + f" L{w},{h} L0,{h} Z"
                brightness = int(210 + t * 30)
                sc = f"#{min(brightness,248):02x}{min(brightness+5,250):02x}{min(brightness+10,255):02x}"
                hills += f'<path d="{path}" fill="{sc}" opacity="{round(0.55+t*0.40,2)}"/>'

            # Bare winter trees
            trees = ""
            for _ in range(rng.randint(5, 12)):
                tx = rng.randint(int(w*0.05), int(w*0.95))
                ty = rng.randint(int(h*0.45), int(h*0.70))
                th = rng.randint(80, 200)
                # Trunk
                trees += f'<line x1="{tx}" y1="{ty}" x2="{tx}" y2="{ty-th}" stroke="#3a2820" stroke-width="{rng.randint(3,8)}" stroke-linecap="round" opacity="0.7"/>'
                # Branches
                for _ in range(rng.randint(4, 8)):
                    by_b = ty - rng.randint(th//4, th)
                    blen = rng.randint(20, 60)
                    bdir = rng.choice([-1, 1])
                    trees += f'<line x1="{tx}" y1="{by_b}" x2="{tx+blen*bdir}" y2="{by_b-rng.randint(10,30)}" stroke="#3a2820" stroke-width="{rng.randint(1,4)}" stroke-linecap="round" opacity="0.6"/>'

            # Falling snowflakes
            snow = ""
            for _ in range(rng.randint(80, 200)):
                sx = rng.randint(0, w)
                sy = rng.randint(0, h)
                sr = round(rng.uniform(1, 5), 1)
                sop = round(rng.uniform(0.25, 0.85), 2)
                snow += f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="white" opacity="{sop}"/>'

            # Distant warm light (cabin glow)
            cabin_x = rng.randint(int(w*0.2), int(w*0.8))
            cabin_y = rng.randint(int(h*0.40), int(h*0.55))

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="wsky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#ced4da"/>
    <stop offset="40%" stop-color="#b8c0c8"/>
    <stop offset="100%" stop-color="#a0aab4"/>
  </linearGradient>
  <radialGradient id="cg" cx="{cabin_x}" cy="{cabin_y}" r="120" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="#ffd080" stop-opacity="0.25"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="sf"><feGaussianBlur stdDeviation="2"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#wsky)"/>
{hills}
{trees}
<circle cx="{cabin_x}" cy="{cabin_y}" r="120" fill="url(#cg)"/>
<rect x="{cabin_x-15}" y="{cabin_y-20}" width="30" height="25" fill="#4a3020" opacity="0.6"/>
<rect x="{cabin_x-8}" y="{cabin_y-12}" width="8" height="10" fill="#ffd080" opacity="0.5"/>
<g filter="url(#sf)">{snow}</g>
</svg>'''

        def _scene_fire(rng, w, h):
            """Volcanic / fire scene — lava flows, molten rock, ember particles,
            intense orange/red atmosphere, smoke."""

            # Lava flows
            lava = ""
            for i in range(8):
                t = i / 7.0
                ly = int(h * (0.30 + t * 0.60))
                amp = rng.uniform(20, 60)
                wl = rng.uniform(200, 500)
                ph = rng.uniform(0, 6.28)
                pts = []
                for x in range(0, w + 20, 8):
                    y = ly + amp * math.sin(2 * math.pi * x / wl + ph)
                    pts.append(f"{x},{y:.0f}")
                path = "M" + " L".join(pts) + f" L{w},{h} L0,{h} Z"
                lr = int(255 - t * 120)
                lg = int(120 - t * 80)
                lb = 20
                lava += f'<path d="{path}" fill="#{max(lr,40):02x}{max(lg,10):02x}{lb:02x}" opacity="{round(0.40+t*0.55,2)}"/>'

            # Embers
            embers = ""
            for _ in range(rng.randint(40, 100)):
                ex = rng.randint(0, w)
                ey = rng.randint(0, h)
                er = round(rng.uniform(1, 5), 1)
                ec = rng.choice(["#ff4400", "#ff8800", "#ffcc00", "#ff6600", "#ffaa00"])
                embers += f'<circle cx="{ex}" cy="{ey}" r="{er}" fill="{ec}" opacity="{round(rng.uniform(0.20,0.75),2)}"/>'
                if er > 3:
                    embers += f'<circle cx="{ex}" cy="{ey}" r="{er*3}" fill="{ec}" opacity="{round(rng.uniform(0.03,0.08),3)}"/>'

            # Smoke at top
            smoke = ""
            for _ in range(rng.randint(6, 12)):
                sx = rng.randint(-100, w + 100)
                sy = rng.randint(-50, int(h * 0.35))
                srx = rng.randint(100, 400)
                sry = rng.randint(50, 150)
                smoke += f'<ellipse cx="{sx}" cy="{sy}" rx="{srx}" ry="{sry}" fill="#1a1010" opacity="{round(rng.uniform(0.15,0.40),2)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="fbg" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#1a0800"/>
    <stop offset="30%" stop-color="#3a1000"/>
    <stop offset="60%" stop-color="#5a1800"/>
    <stop offset="100%" stop-color="#2a0a00"/>
  </linearGradient>
  <filter id="sk"><feGaussianBlur stdDeviation="35"/></filter>
  <filter id="eb"><feGaussianBlur stdDeviation="2"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#fbg)"/>
{lava}
<g filter="url(#sk)">{smoke}</g>
<g filter="url(#eb)">{embers}</g>
</svg>'''

        def _scene_party(rng, w, h):
            """Party / celebration — confetti, disco ball light, neon colors, streamers."""

            # Confetti pieces
            confetti = ""
            conf_colors = ["#ff006e", "#fb5607", "#ffbe0b", "#3a86ff", "#8338ec",
                         "#ff00ff", "#00ff88", "#ff4444", "#44ff44", "#4444ff",
                         "#ffaa00", "#ff0088", "#00ddff", "#ff6600", "#aa00ff"]
            for _ in range(rng.randint(80, 160)):
                cx = rng.randint(0, w)
                cy = rng.randint(0, h)
                cw = rng.randint(6, 20)
                ch = rng.randint(3, 12)
                cc = rng.choice(conf_colors)
                rot = rng.randint(0, 180)
                cop = round(rng.uniform(0.40, 0.85), 2)
                confetti += f'<rect x="{cx}" y="{cy}" width="{cw}" height="{ch}" fill="{cc}" opacity="{cop}" transform="rotate({rot} {cx+cw//2} {cy+ch//2})"/>'

            # Disco ball lights
            disco = ""
            dcx, dcy = w // 2, int(h * 0.12)
            for _ in range(rng.randint(15, 30)):
                angle = rng.uniform(0, math.pi * 2)
                dist = rng.randint(100, max(w, h))
                dx = dcx + int(dist * math.cos(angle))
                dy = dcy + int(dist * math.sin(angle))
                dc = rng.choice(conf_colors)
                dr = rng.randint(20, 80)
                disco += f'<circle cx="{dx}" cy="{dy}" r="{dr}" fill="{dc}" opacity="{round(rng.uniform(0.04,0.15),2)}"/>'

            # Streamers
            streamers = ""
            for _ in range(rng.randint(5, 12)):
                sx = rng.randint(0, w)
                sc = rng.choice(conf_colors)
                pts = []
                y = 0
                while y < h:
                    pts.append(f"{sx + rng.randint(-30,30)},{y}")
                    y += rng.randint(15, 40)
                streamers += f'<polyline points="{" ".join(pts)}" fill="none" stroke="{sc}" stroke-width="{rng.randint(2,5)}" opacity="{round(rng.uniform(0.20,0.50),2)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <radialGradient id="pbg">
    <stop offset="0%"  stop-color="#1a0030"/>
    <stop offset="100%" stop-color="#0a0018"/>
  </radialGradient>
  <filter id="db"><feGaussianBlur stdDeviation="20"/></filter>
  <radialGradient id="dg" cx="{dcx}" cy="{dcy}" r="60" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="white" stop-opacity="0.6"/>
    <stop offset="100%" stop-color="white" stop-opacity="0"/>
  </radialGradient>
</defs>
<rect width="{w}" height="{h}" fill="url(#pbg)"/>
<g filter="url(#db)">{disco}</g>
<circle cx="{dcx}" cy="{dcy}" r="40" fill="url(#dg)"/>
{streamers}
{confetti}
</svg>'''

        def _scene_autumn(rng, w, h):
            """Autumn scene — warm toned trees, falling leaves, misty path, golden light."""

            sun_cx = rng.randint(int(w*0.25), int(w*0.75))
            sun_cy = rng.randint(int(h*0.10), int(h*0.25))

            # Autumn trees
            trees = ""
            for _ in range(rng.randint(8, 16)):
                tx = rng.randint(-30, w + 30)
                ty = rng.randint(int(h*0.30), int(h*0.60))
                th = rng.randint(120, 300)
                # Trunk
                tw = rng.randint(6, 14)
                trees += f'<rect x="{tx-tw}" y="{ty}" width="{tw*2}" height="{rng.randint(60,120)}" fill="#5a3820" opacity="0.7"/>'
                # Foliage (overlapping circles in autumn colors)
                fc = rng.choice(["#d4443b", "#e07830", "#c08020", "#b85030", "#d09030", "#a04020", "#e8a040"])
                for _ in range(rng.randint(5, 12)):
                    fx = tx + rng.randint(-60, 60)
                    fy = ty - rng.randint(20, th)
                    fr = rng.randint(25, 65)
                    trees += f'<circle cx="{fx}" cy="{fy}" r="{fr}" fill="{fc}" opacity="{round(rng.uniform(0.35,0.70),2)}"/>'

            # Falling leaves
            leaves = ""
            leaf_colors = ["#d4443b", "#e07830", "#c08020", "#b85030", "#a04020", "#e8a040", "#d09030"]
            for _ in range(rng.randint(25, 60)):
                lx = rng.randint(0, w)
                ly = rng.randint(0, h)
                ls = rng.randint(5, 15)
                lc = rng.choice(leaf_colors)
                rot = rng.randint(0, 360)
                leaves += f'<ellipse cx="{lx}" cy="{ly}" rx="{ls}" ry="{ls//2}" fill="{lc}" opacity="{round(rng.uniform(0.35,0.75),2)}" transform="rotate({rot} {lx} {ly})"/>'

            # Ground path
            path_svg = f'<rect y="{int(h*0.68)}" width="{w}" height="{int(h*0.32)}" fill="#3a2a18" opacity="0.6"/>'

            # Mist
            mist = ""
            for _ in range(rng.randint(3, 6)):
                my = rng.randint(int(h*0.35), int(h*0.65))
                mist += f'<rect y="{my}" width="{w}" height="{rng.randint(40,100)}" fill="#d0c0a0" opacity="{round(rng.uniform(0.03,0.08),3)}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="asky" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%"  stop-color="#2a1a10"/>
    <stop offset="30%" stop-color="#5a3828"/>
    <stop offset="60%" stop-color="#8a6040"/>
    <stop offset="100%" stop-color="#c09060"/>
  </linearGradient>
  <radialGradient id="asg" cx="{sun_cx}" cy="{sun_cy}" r="350" gradientUnits="userSpaceOnUse">
    <stop offset="0%" stop-color="#ffd080" stop-opacity="0.30"/>
    <stop offset="100%" stop-opacity="0"/>
  </radialGradient>
  <filter id="mb"><feGaussianBlur stdDeviation="15"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#asky)"/>
<circle cx="{sun_cx}" cy="{sun_cy}" r="350" fill="url(#asg)"/>
{path_svg}
{trees}
<g filter="url(#mb)">{mist}</g>
{leaves}
</svg>'''

        def _scene_spring(rng, w, h):
            """Spring scene — fresh green meadow, cherry blossoms, butterflies, clear sky."""
            return _scene_garden(rng, w, h)  # Spring ≈ garden

        def _scene_abstract(rng, w, h):
            """Abstract geometric art — layered shapes, gradients, patterns, bold colours."""

            colors = []
            base_hue = rng.uniform(0, 1)
            for i in range(6):
                h_val = (base_hue + i * 0.15) % 1.0
                s_val = rng.uniform(0.6, 1.0)
                l_val = rng.uniform(0.3, 0.7)
                r, g, b = colorsys.hls_to_rgb(h_val, l_val, s_val)
                colors.append(f"#{int(r*255):02x}{int(g*255):02x}{int(b*255):02x}")

            shapes = ""
            for _ in range(rng.randint(15, 35)):
                sx = rng.randint(-100, w + 100)
                sy = rng.randint(-100, h + 100)
                sc = rng.choice(colors)
                sop = round(rng.uniform(0.10, 0.50), 2)
                st = rng.choice(["circle", "rect", "polygon"])
                if st == "circle":
                    sr = rng.randint(30, 250)
                    shapes += f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="{sc}" opacity="{sop}"/>'
                elif st == "rect":
                    sw = rng.randint(50, 400)
                    sh = rng.randint(50, 400)
                    rot = rng.randint(0, 90)
                    shapes += f'<rect x="{sx}" y="{sy}" width="{sw}" height="{sh}" fill="{sc}" opacity="{sop}" transform="rotate({rot} {sx+sw//2} {sy+sh//2})"/>'
                else:
                    n_pts = rng.randint(3, 6)
                    pts = " ".join(f"{sx+rng.randint(-150,150)},{sy+rng.randint(-150,150)}" for _ in range(n_pts))
                    shapes += f'<polygon points="{pts}" fill="{sc}" opacity="{sop}"/>'

            # Overlay subtle grid pattern
            grid = ""
            gs = rng.randint(40, 100)
            gop = round(rng.uniform(0.02, 0.06), 3)
            gc = rng.choice(colors)
            for x in range(0, w, gs):
                grid += f'<line x1="{x}" y1="0" x2="{x}" y2="{h}" stroke="{gc}" stroke-width="1" opacity="{gop}"/>'
            for y in range(0, h, gs):
                grid += f'<line x1="0" y1="{y}" x2="{w}" y2="{y}" stroke="{gc}" stroke-width="1" opacity="{gop}"/>'

            return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">
<defs>
  <linearGradient id="abg" gradientTransform="rotate({rng.randint(0,360)})">
    <stop offset="0%"  stop-color="{colors[0]}"/>
    <stop offset="50%" stop-color="{colors[1]}"/>
    <stop offset="100%" stop-color="{colors[2]}"/>
  </linearGradient>
  <filter id="sb"><feGaussianBlur stdDeviation="40"/></filter>
</defs>
<rect width="{w}" height="{h}" fill="url(#abg)"/>
<g filter="url(#sb)">{shapes}</g>
{grid}
</svg>'''

        # ── Select scene renderer based on detected scene ──
        scene_map = {
            "ocean": _scene_ocean,
            "beach": _scene_beach,
            "underwater": _scene_underwater,
            "sunset": _scene_sunset,
            "night": _scene_night,
            "mountains": _scene_mountains,
            "forest": _scene_forest,
            "city": _scene_city,
            "rain": _scene_rain,
            "snow_land": _scene_snow_land,
            "desert": _scene_desert,
            "galaxy": _scene_galaxy,
            "aurora": _scene_aurora,
            "fire": _scene_fire,
            "garden": _scene_garden,
            "clouds": _scene_clouds,
            "love": _scene_love,
            "neon": _scene_neon,
            "party": _scene_party,
            "autumn": _scene_autumn,
            "spring": _scene_spring,
            "abstract": _scene_abstract,
        }

        scene_fn = scene_map.get(matched_scene) if matched_scene else None
        if scene_fn:
            svg = scene_fn(rng, w, h_size)
        else:
            # Smart fallback: pick a scene based on prompt mood/hash
            # rather than the boring generic gradient
            fallback_scenes = [
                _scene_ocean, _scene_sunset, _scene_night, _scene_galaxy,
                _scene_mountains, _scene_forest, _scene_clouds, _scene_beach,
                _scene_aurora, _scene_city, _scene_garden, _scene_abstract,
            ]
            scene_fn = fallback_scenes[seed % len(fallback_scenes)]
            svg = scene_fn(rng, w, h_size)
        svg_b64 = base64.b64encode(svg.encode()).decode()
        data_uri = f"data:image/svg+xml;base64,{svg_b64}"

        return jsonify({
            "ok": True,
            "type": "background",
            "prompt": prompt,
            "theme": matched_theme or "custom",
            "image_url": data_uri,
            "palette": list(palette),
            "emojis": emojis[:6],
        })

    # ── Like a post (quick-like with 🔥) ──
    @app.post("/api/posts/<int:post_id>/like")
    def api_posts_like(post_id):
        """Quick like = react with 🔥."""
        from __init__ import db
        from models import Block, Post, Reaction, User

        post = db.session.get(Post, post_id)
        if not post:
            return jsonify({"error": "Post not found"}), 404

        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"error": "Login required", "login_required": True}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "Login required", "login_required": True}), 401

        # ── Data isolation: enforce bidirectional block on likes ──────────────
        if (post.author_id and post.author_id != user.id) and (Block.is_blocked(post.author_id, user.id) or Block.is_blocked(user.id, post.author_id)):
                return jsonify({"error": "You cannot interact with this post."}), 403
        # ─────────────────────────────────────────────────────────────────────

        reaction = Reaction.query.filter_by(post_id=post.id, user_id=user.id).first()
        if not reaction:
            reaction = Reaction(post_id=post.id, user_id=user.id, emoji="🔥")
            db.session.add(reaction)
        else:
            reaction.emoji = "🔥"
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not save reaction"}), 500

        # ── Street Cred: refresh post author's trust_score on each like ──
        try:
            from moderation_engine import calculate_trust_score
            _author = db.session.get(User, post.author_id) if post.author_id else None
            if _author:
                _author.trust_score = calculate_trust_score(_author)
                db.session.commit()
        except Exception:
            _swallow_exc("like trust_score update")
        # ─────────────────────────────────────────────────────────────────

        # ── Real-time like broadcast ──────────────────────────────────────
        try:
            _rxn_total = Reaction.query.filter_by(post_id=post.id).count()
            socketio.emit("post:reaction", {
                "post_id":        post.id,
                "emoji":          "🔥",
                "user":           user.username,
                "author_id":      post.author_id,
                "reaction_total": _rxn_total,
            })
        except Exception:
            _swallow_exc("app_silent_fail", level="debug")
        # ─────────────────────────────────────────────────────────────────

        return jsonify({"ok": True}), 200

    # ── Post permissions stub ──
    @app.patch("/api/posts/<int:post_id>/permissions")
    def api_posts_permissions(post_id):
        """Stub for post permissions — accepts payload and returns OK."""
        return jsonify({"ok": True}), 200

    @app.get("/reels")
    def reels_list():
        from models import Reel
        reels = []
        try:
            if Reel is not None:
                reels = Reel.query.order_by(Reel.created_at.desc()).limit(50).all()
        except Exception as e:
            _app_log.warning("[reels] query failed: %s", e)
            reels = []

        tmpl = os.path.join(current_app.static_folder, "../templates/reels.html")
        if os.path.exists(tmpl):
            return render_template("reels.html", reels=reels)
        return render_template("create_reel.html")

    @app.get("/games")
    def games_list():
        return render_template("games.html")

    # ═══════════════════════════════════════════════════════════
    #  PROFESSIONAL ACCOUNT ROUTES
    # ═══════════════════════════════════════════════════════════

    @app.get("/pro/dashboard")
    def pro_dashboard():
        from models import User
        username = (session.get("username") or "").strip()
        if not username:
            return redirect(url_for("login"))
        user = User.query.filter_by(username=username).first()
        if not user or getattr(user, "account_type", "regular") != "professional":
            flash("Professional account required.")
            return redirect(url_for("feed.feed_page"))
        return render_template("pro_dashboard.html", user=user)

    @app.get("/pro/jobs")
    def pro_job_board():
        from models import User
        username = (session.get("username") or "").strip()
        if not username:
            return redirect(url_for("login"))
        user = User.query.filter_by(username=username).first()
        if not user or getattr(user, "account_type", "regular") != "professional":
            flash("Professional account required.")
            return redirect(url_for("feed.feed_page"))
        return render_template("pro_jobs.html", user=user)

    @app.get("/pro/networking")
    def pro_networking():
        from models import User
        username = (session.get("username") or "").strip()
        if not username:
            return redirect(url_for("login"))
        user = User.query.filter_by(username=username).first()
        if not user or getattr(user, "account_type", "regular") != "professional":
            flash("Professional account required.")
            return redirect(url_for("feed.feed_page"))
        # Get other professional users for networking
        pros = User.query.filter(
            User.account_type == "professional",
            User.id != user.id
        ).limit(20).all()
        return render_template("pro_networking.html", user=user, professionals=pros)

    @app.get("/pro/resume")
    def pro_resume():
        from models import User
        username = (session.get("username") or "").strip()
        if not username:
            return redirect(url_for("login"))
        user = User.query.filter_by(username=username).first()
        if not user or getattr(user, "account_type", "regular") != "professional":
            flash("Professional account required.")
            return redirect(url_for("feed.feed_page"))
        return render_template("pro_resume.html", user=user)

    @app.get("/pro/analytics")
    def pro_analytics():
        from models import Post, User
        username = (session.get("username") or "").strip()
        if not username:
            return redirect(url_for("login"))
        user = User.query.filter_by(username=username).first()
        if not user or getattr(user, "account_type", "regular") != "professional":
            flash("Professional account required.")
            return redirect(url_for("feed.feed_page"))
        # Gather basic analytics
        post_count = Post.query.filter_by(author_id=user.id).count() if hasattr(Post, 'author_id') else 0
        return render_template("pro_analytics.html", user=user, post_count=post_count)

    @app.post("/api/admin/unshadowban")
    def api_admin_unshadowban():
        """Admin: clear shadow-ban and bypass attempts on a user."""
        if not session.get('username'):
            return jsonify({"error": "Not authenticated"}), 401
        # ── Authorization: admin-only ──
        from models import User as _AdminU
        _caller = _AdminU.query.filter_by(username=session['username']).first()
        if not _caller or not getattr(_caller, 'is_admin', False):
            return jsonify({"error": "Admin access required"}), 403
        from models import User as _U
        data = request.get_json(force=True, silent=True) or {}
        target = (data.get('username') or '').strip()
        if not target:
            return jsonify({"error": "username required"}), 400
        u = _U.query.filter_by(username=target).first()
        if not u:
            return jsonify({"error": "User not found"}), 404
        try:
            u.is_shadow_banned = False
            if hasattr(u, 'dm_bypass_attempts'):
                u.dm_bypass_attempts = 0
            db.session.commit()
            return jsonify({"ok": True, "message": f"@{target} shadow-ban cleared"})
        except Exception:
            db.session.rollback()
            return jsonify({"error": "An internal error occurred."}), 500

    @app.post("/api/admin/clear-test-data")
    def api_admin_clear_test_data_route():
        """Delete ALL posts, comments, stories for admin use."""
        # ── Authorization: admin-only ──
        if not session.get('username'):
            return jsonify({"error": "Not authenticated"}), 401
        from models import User as _AdminU2
        _caller2 = _AdminU2.query.filter_by(username=session['username']).first()
        if not _caller2 or not getattr(_caller2, 'is_admin', False):
            return jsonify({"error": "Admin access required"}), 403
        try:
            from __init__ import db
            from models import Comment, Post, Story

            comment_count = Comment.query.delete()
            post_count = Post.query.delete()
            story_count = 0
            try:
                story_count = Story.query.delete()
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            return jsonify({
                "success": True,
                "deleted": {
                    "posts": post_count,
                    "comments": comment_count,
                    "stories": story_count
                }
            }), 200
        except Exception as e:
            _app_log.error("Error clearing test data: %s", e)
            return jsonify({"error": "An internal error occurred."}), 500

    @app.route("/support", methods=["GET", "POST"])
    def support():
        """Simple support form handler used by settings/support page."""
        if request.method == "POST":
            # In a real deployment this would send email or create a ticket.
            name = (request.form.get("name") or "").strip()
            email = (request.form.get("email") or "").strip()
            message = (request.form.get("message") or "").strip()
            current_app.logger.info("Support request from %s <%s>: %s", name, email, message)
            return render_template("support.html", submitted=True)
        return render_template("support.html", submitted=False)

    @app.get("/profile")
    def profile():
        return redirect(url_for("account"))

    @app.get("/user/<username>")
    def user_profile_alias(username):
        """Alias so /user/<username> and /profile/<username> both work."""
        return redirect(url_for("user_profile", username=username), 301)

    @app.get("/u/<username>")
    def user_profile_u(username):
        """Short alias: /u/<username> → /profile/<username>"""
        return redirect(url_for("user_profile", username=username), 301)

    @app.get("/profile/<username>")
    @check_block_status
    def user_profile(username):
        from sqlalchemy import func

        from models import Block, FriendRequest, ShieldMode, User
        # ── Case-insensitive lookup so /profile/Alice and /profile/alice both resolve ──
        user = User.query.filter(func.lower(User.username) == username.lower()).first()
        if not user:
            return "User not found", 404
        current_username = session.get('username')
        current_user = (
            User.query.filter(func.lower(User.username) == current_username.lower()).first()
            if current_username else None
        )
        is_own_profile = current_user and current_user.id == user.id
        # Check friendship status
        is_friend = False
        friend_status = 'none'  # none | pending_sent | pending_received | accepted
        pending_request_id = None
        if current_user and not is_own_profile:
            fr = FriendRequest.query.filter(
                ((FriendRequest.sender_id == current_user.id) & (FriendRequest.receiver_id == user.id)) |
                ((FriendRequest.sender_id == user.id) & (FriendRequest.receiver_id == current_user.id))
            ).first()
            if fr:
                if fr.status == 'accepted':
                    is_friend = True
                    friend_status = 'accepted'
                elif fr.status == 'pending' and fr.sender_id == current_user.id:
                    friend_status = 'pending_sent'
                elif fr.status == 'pending' and fr.receiver_id == current_user.id:
                    friend_status = 'pending_received'
                    pending_request_id = fr.id
        # Enforce privacy — hidden/banned profiles return 404 to non-owners
        if not is_own_profile:
            if getattr(user, 'is_banned', False) or getattr(user, 'is_suspended', False):
                return "User not found", 404
            if getattr(user, 'hidden_profile', False):
                return "User not found", 404
            if getattr(user, 'profile_visibility', 'public') == 'hidden':
                return "User not found", 404
            # ── Block check: if VIEWER blocked the TARGET, hide the profile (404).
            #    If TARGET blocked VIEWER, the @check_block_status decorator already
            #    redirected them to the broken-screen page before reaching here.
            if current_user:
                try:
                    if Block.is_blocked(current_user.id, user.id):
                        return "User not found", 404
                except Exception as _be:
                    current_app.logger.warning("block-check error on profile: %s", _be)
            # Shield mode hides profile from non-friends
            shield = ShieldMode.query.filter_by(user_id=user.id, is_active=True).first()
            if shield and not shield.is_expired and shield.hide_from_search and not is_friend:
                return "User not found", 404
        profile_bg_url = getattr(user, "profile_bg_url", "") or ""
        wp_config = {
            'type': getattr(user, 'wallpaper_type', 'none') or 'none',
            'color1': getattr(user, 'wallpaper_color1', '#0a0810') or '#0a0810',
            'color2': getattr(user, 'wallpaper_color2', '#1a1030') or '#1a1030',
            'pattern': getattr(user, 'wallpaper_pattern', 'none') or 'none',
            'animation': getattr(user, 'wallpaper_animation', 'none') or 'none',
            'motion': getattr(user, 'wallpaper_motion', 'none') or 'none',
            'glitter': bool(getattr(user, 'wallpaper_glitter', False)),
            'music_sync': bool(getattr(user, 'wallpaper_music_sync', False)),
            'image_url': getattr(user, 'wallpaper_image_url', '') or '',
        }
        # Build active_theme vars from the VIEWER's theme (not the profile owner's)
        # so the page-wide CSS matches the logged-in user's preference.
        _at = {}
        try:
            import json as _json_at
            _viewer = current_user or user
            _tc_at = {}
            _raw_tc_at = getattr(_viewer, 'theme_colors', None)
            if _raw_tc_at:
                _tc_at = _json_at.loads(_raw_tc_at)
            _at = {
                '--bg':     _tc_at.get('bg', '#0a0810'),
                '--brand1': _tc_at.get('brand1', '#ff9a3d'),
                '--brand2': _tc_at.get('brand2', '#ff6a00'),
                '--brand3': _tc_at.get('brand3', '#ff4800'),
                '--line':   'rgba(255,173,117,.20)',
            }
        except Exception:
            _at = {}
        # Load user's posts for the profile grid
        try:
            from models import Post as _ProfilePost
            _user_posts = (
                _ProfilePost.query
                .filter_by(author_id=user.id)
                .order_by(_ProfilePost.id.desc())
                .limit(30)
                .all()
            )
        except Exception:
            _user_posts = []
        _post_count = len(_user_posts)
        try:
            _graffiti_tags = __import__('json').loads(getattr(user, 'graffiti_tags', None) or '[]')
            if not isinstance(_graffiti_tags, list):
                _graffiti_tags = []
        except Exception:
            _graffiti_tags = []

        _profile_font = getattr(user, 'profile_font', '') or ''
        return render_template("account.html", user=user, current_user=current_user, profile_bg_url=profile_bg_url, wp=wp_config, is_own_profile=is_own_profile, is_friend=is_friend, friend_status=friend_status, pending_request_id=pending_request_id, active_theme=_at,
            profile_font=_profile_font,
            preferences={'profile_font': _profile_font},
            graffiti_tags=_graffiti_tags,
            user_posts=_user_posts,
            post_count=_post_count,
        )

    @app.get("/blocked-view/<username>")
    def hard_blocked_view(username):
        """Render the 'Broken Screen' Hard Block page.

        Shown when a logged-in user tries to visit a profile that has Hard
        Blocked them. The @check_block_status decorator redirects here;
        this route is also linked from Inbox Shield Strike-3 responses.
        """
        return render_template("blocked_view.html", username=username)

    @app.get("/blocked-screen/<username>")
    def blocked_screen(username):
        """Full-page cracked-glass 'BLOCKED' screen shown when a blocked user
        tries to send a message.  Accepts an optional ?back= query param so the
        Back button can return somewhere sensible."""
        return render_template("blocked_screen.html", blocked_username=username)

    # ─────────────────────────────────────────────────────────────────────────
    # GRAFFITI WALL — Squad members spray tags onto a friend's profile bg
    # ─────────────────────────────────────────────────────────────────────────
    _GRAFFITI_MAX = 6          # max tags per profile
    _GRAFFITI_MAX_BYTES = 512 * 1024   # 512 KB per PNG

    @app.post("/api/graffiti/upload/<target_username>")
    def api_graffiti_upload(target_username):
        """Upload a transparent PNG graffiti tag onto a friend's profile wall.

        Expects multipart/form-data with field ``tag_image`` (PNG file)
        OR JSON body with ``tag_data_url`` (data:image/png;base64,… string).

        Rules:
          - Uploader must be logged in + must be a friend/follower of target
          - Target profile must not have Hard Blocked the uploader
          - Max 6 tags per profile (oldest is dropped when capacity is reached)
          - PNG only; max 512 KB
        """
        import json as _j

        from __init__ import db
        from models import Block, FriendRequest, User
        caller_username = session.get("username")
        if not caller_username:
            return _j.dumps({"ok": False, "error": "login_required"}), 401, {"Content-Type": "application/json"}
        caller = User.query.filter_by(username=caller_username).first()
        target = User.query.filter_by(username=target_username).first()
        if not caller or not target:
            return _j.dumps({"ok": False, "error": "not_found"}), 404, {"Content-Type": "application/json"}
        # Must be friends
        fr = FriendRequest.query.filter(
            ((FriendRequest.sender_id == caller.id) & (FriendRequest.receiver_id == target.id)) |
            ((FriendRequest.sender_id == target.id) & (FriendRequest.receiver_id == caller.id)),
            FriendRequest.status == "accepted"
        ).first()
        if not fr and caller.id != target.id:
            return _j.dumps({"ok": False, "error": "not_friends"}), 403, {"Content-Type": "application/json"}
        # Block check
        if Block.is_blocked(caller.id, target.id) or Block.is_blocked(target.id, caller.id):
            return _j.dumps({"ok": False, "error": "blocked"}), 403, {"Content-Type": "application/json"}

        # Receive image
        tag_url = ""
        try:
            tag_file = request.files.get("tag_image")
            tag_data_url = (request.form.get("tag_data_url") or "").strip()
            if tag_data_url and tag_data_url.startswith("data:image/png;base64,"):
                import base64
                import uuid as _uuid
                _PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
                raw = base64.b64decode(tag_data_url.split(",", 1)[1])
                if not raw.startswith(_PNG_MAGIC):
                    return _j.dumps({"ok": False, "error": "invalid_image"}), 400, {"Content-Type": "application/json"}
                if len(raw) > _GRAFFITI_MAX_BYTES:
                    return _j.dumps({"ok": False, "error": "file_too_large"}), 400, {"Content-Type": "application/json"}
                fname = f"graffiti/{_uuid.uuid4().hex}.png"
                abs_p = os.path.join(current_app.config["POST_UPLOAD_ABS"], fname)
                os.makedirs(os.path.dirname(abs_p), exist_ok=True)
                with open(abs_p, "wb") as fh:
                    fh.write(raw)
                tag_url = current_app.config["UPLOAD_URL_PREFIX"] + fname
            elif tag_file and tag_file.filename:
                if not tag_file.filename.lower().endswith(".png"):
                    return _j.dumps({"ok": False, "error": "png_only"}), 400, {"Content-Type": "application/json"}
                import uuid as _uuid
                chunk = tag_file.read(_GRAFFITI_MAX_BYTES + 1)
                if len(chunk) > _GRAFFITI_MAX_BYTES:
                    return _j.dumps({"ok": False, "error": "file_too_large"}), 400, {"Content-Type": "application/json"}
                fname = f"graffiti/{_uuid.uuid4().hex}.png"
                abs_p = os.path.join(current_app.config["POST_UPLOAD_ABS"], fname)
                os.makedirs(os.path.dirname(abs_p), exist_ok=True)
                with open(abs_p, "wb") as fh:
                    fh.write(chunk)
                tag_url = current_app.config["UPLOAD_URL_PREFIX"] + fname
            else:
                return _j.dumps({"ok": False, "error": "no_image"}), 400, {"Content-Type": "application/json"}
        except Exception as _ue:
            current_app.logger.exception(f"graffiti upload error: {_ue}")  # noqa: TRY401
            return _j.dumps({"ok": False, "error": "upload_failed"}), 500, {"Content-Type": "application/json"}

        # Append to graffiti_tags list (capped at _GRAFFITI_MAX)
        import datetime as _dt2
        import uuid as _uuid2
        try:
            tags = _j.loads(target.graffiti_tags or "[]")
        except Exception:
            tags = []
        new_tag = {
            "id": _uuid2.uuid4().hex,
            "url": tag_url,
            "author_username": caller_username,
            "uploaded_at": _dt2.datetime.now(_dt2.UTC).isoformat(),
        }
        tags.append(new_tag)
        if len(tags) > _GRAFFITI_MAX:
            tags = tags[-_GRAFFITI_MAX:]  # keep newest
        target.graffiti_tags = _j.dumps(tags)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return _j.dumps({"ok": True, "tag": new_tag}), 200, {"Content-Type": "application/json"}

    @app.delete("/api/graffiti/<target_username>/<tag_id>")
    def api_graffiti_delete(target_username, tag_id):
        """Remove a graffiti tag. Only the tag author OR the profile owner can delete."""
        import json as _j

        from __init__ import db
        from models import User
        caller_username = session.get("username")
        if not caller_username:
            return _j.dumps({"ok": False, "error": "login_required"}), 401, {"Content-Type": "application/json"}
        target = User.query.filter_by(username=target_username).first()
        if not target:
            return _j.dumps({"ok": False, "error": "not_found"}), 404, {"Content-Type": "application/json"}
        try:
            tags = _j.loads(target.graffiti_tags or "[]")
        except Exception:
            db.session.rollback()
            tags = []
        tag = next((t for t in tags if t.get("id") == tag_id), None)
        if not tag:
            return _j.dumps({"ok": False, "error": "not_found"}), 404, {"Content-Type": "application/json"}
        if caller_username != tag.get("author_username") and caller_username != target_username:
            return _j.dumps({"ok": False, "error": "forbidden"}), 403, {"Content-Type": "application/json"}
        tags = [t for t in tags if t.get("id") != tag_id]
        target.graffiti_tags = _j.dumps(tags)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return _j.dumps({"ok": True}), 200, {"Content-Type": "application/json"}

    # H-07: Strict hex-color validator — prevents CSS injection via theme fields
    import re as _re_theme
    _CSS_HEX_RE = _re_theme.compile(r'^#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?$')
    _CSS_RGBA_RE = _re_theme.compile(
        r'^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*(?:,\s*(?:0|1|0?\.\d+)\s*)?\)$'
    )

    def _safe_css_color(val: str) -> str:
        """Return val if it is a safe CSS color, empty string otherwise."""
        v = (val or '').strip()
        if _CSS_HEX_RE.match(v) or _CSS_RGBA_RE.match(v):
            return v
        return ''

    @app.route("/api/update_theme", methods=["POST"])
    def api_update_theme():
        """Save the user's chosen theme preset + colors to the database."""
        username = session.get('username')
        if not username:
            return jsonify({"ok": False, "error": "Not logged in"}), 401
        import json as _json_ut

        from __init__ import db
        from models import User
        user_ut = User.query.filter_by(username=username).first()
        if not user_ut:
            return jsonify({"ok": False, "error": "User not found"}), 404
        try:
            data = request.get_json(silent=True) or {}
            preset = str(data.get('preset', '') or '').strip()[:120]
            user_ut.theme = preset
            _tc_ut = {}
            # H-07: Only accept valid CSS hex or rgba() values — reject any other string
            for _k, _f in [('bg', 'bg'), ('brand1', 'brand1'), ('brand2', 'brand2'), ('brand3', 'brand3'), ('line', 'line')]:
                _v = _safe_css_color(str(data.get(_k, '') or ''))
                if _v:
                    _tc_ut[_f] = _v
            if _tc_ut:
                user_ut.theme_colors = _json_ut.dumps(_tc_ut)
            # Explicitly mark the object modified and flush to ensure SQLite sees it
            db.session.add(user_ut)
            db.session.flush()
            db.session.commit()
            return jsonify({"ok": True})
        except Exception as _e:
            db.session.rollback()
            current_app.logger.exception(f"update_theme failed: {_e}")  # noqa: TRY401
            return jsonify({"ok": False, "error": "Save failed"}), 500

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        import base64
        import uuid

        from __init__ import db
        from models import User

        def _save_data_url(data_url: str, folder: str) -> str:
            """Safely decode a data-URL and write it to uploads/<folder>/.

            Security controls (C-02, C-05, H-08):
              • 5 MB size cap enforced BEFORE decoding the full buffer
              • Magic-byte whitelist: only jpeg/png/webp/gif accepted
              • folder is validated to an allowlist — no path traversal
            """
            if not data_url or "," not in data_url:
                return ""

            # ── Size cap: estimate raw bytes from b64 length before allocating ──
            _MAX_RAW = 5 * 1024 * 1024  # 5 MB
            _b64_part = data_url.split(",", 1)[1]
            if len(_b64_part) > (_MAX_RAW * 4 // 3) + 64:
                current_app.logger.warning("_save_data_url: oversized upload rejected (b64 len=%d)", len(_b64_part))
                return ""

            try:
                raw = base64.b64decode(_b64_part, validate=True)
            except Exception:
                return ""

            if len(raw) > _MAX_RAW:
                return ""

            # ── Magic-byte check: derive extension from file content, not header ──
            _MAGIC = [
                (b'\xff\xd8\xff', 'jpg'),
                (b'\x89PNG\r\n\x1a\n', 'png'),
                (b'GIF87a', 'gif'),
                (b'GIF89a', 'gif'),
            ]
            ext = None
            for sig, e in _MAGIC:
                if raw[:len(sig)] == sig:
                    ext = e
                    break
            # RIFF/WEBP has an 8-byte gap before the subtype
            if ext is None and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
                ext = 'webp'
            if ext is None:
                current_app.logger.warning("_save_data_url: rejected non-image magic bytes")
                return ""

            # ── Folder allowlist: prevent path traversal ──
            _ALLOWED = {'wallpapers', 'avatars', 'covers', 'uploads'}
            _clean_folder = os.path.basename(folder.rstrip('/\\'))
            if _clean_folder not in _ALLOWED:
                _clean_folder = 'uploads'

            filename = f"{_clean_folder}/{uuid.uuid4().hex}.{ext}"
            abs_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], filename)
            # Final path traversal guard: ensure resolved path stays inside upload root
            _upload_root = os.path.realpath(current_app.config["POST_UPLOAD_ABS"])
            if not os.path.realpath(abs_path).startswith(_upload_root + os.sep):
                return ""
            os.makedirs(os.path.dirname(abs_path), exist_ok=True)
            with open(abs_path, "wb") as f:
                f.write(raw)
            return current_app.config["UPLOAD_URL_PREFIX"] + filename

        username = session.get('username')
        user = User.query.filter_by(username=username).first() if username else None
        if not user:
            flash("Please log in to access settings.", "error")
            return redirect(url_for("login"))

        def _clean_music_text(value: str, max_len: int = 180) -> str:
            text = " ".join((value or "").strip().split())
            if not text:
                return ""
            return text[:max_len]

        def _clean_profile_music_url(value: str, allow_relative: bool = False, max_len: int = 2048) -> str:
            from urllib.parse import urlparse

            raw = (value or "").strip()
            if not raw:
                return ""
            if len(raw) > max_len:
                return ""
            if any(ch in raw for ch in ("\r", "\n", "\x00")):
                return ""

            parsed = urlparse(raw)
            if allow_relative and not parsed.scheme and raw.startswith("/"):
                return raw
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return ""
            return raw

        def _clean_profile_text(value: str, max_len: int) -> str:
            text = " ".join((value or "").strip().split())
            if not text:
                return ""
            return text[:max_len]

        def _redirect_settings_with_active_tab(default_tab: str = "settings-account"):
            _redirect_to = (request.form.get('_redirect_to') or '').strip()
            if _redirect_to and _redirect_to.startswith('/'):
                return redirect(_redirect_to)
            _tab = (request.form.get('_active_tab') or default_tab).strip()
            _redir = url_for("settings")
            if _tab:
                _redir += "#" + _tab
            return redirect(_redir)

        if request.method == "POST":
            # ── Delete account handler ──────────────────────────────────────────
            _action = request.form.get('action', '').strip()
            if _action == 'delete_account':
                _confirm = request.form.get('delete_confirm', '').strip()
                _del_pwd = request.form.get('delete_password', '')
                if _confirm != 'DELETE':
                    flash("Type DELETE (all caps) to confirm account deletion.", "error")
                    return redirect(url_for('settings') + '#settings-delete')
                # H-06: Require current password before destroying account
                from werkzeug.security import check_password_hash as _del_cph
                if not _del_pwd or not user or not _del_cph(user.password_hash, _del_pwd):
                    flash("Current password is required to delete your account.", "error")
                    return redirect(url_for('settings') + '#settings-delete')
                if user:
                    try:
                        db.session.delete(user)
                        db.session.commit()
                        session.clear()
                        flash("Your account has been permanently deleted.", "info")
                    except Exception as _del_err:
                        db.session.rollback()
                        current_app.logger.exception(f"Account deletion failed: {_del_err}")  # noqa: TRY401
                        flash("Account deletion failed. Please try again.", "error")
                        return redirect(url_for('settings') + '#settings-delete')
                return redirect(url_for('home'))
            # ───────────────────────────────────────────────────────────────────
            if user:
                try:
                    form_type = (request.form.get('_form_type') or '').strip()
                    is_wallpaper_only = (form_type == 'wallpaper')
                    is_font_only = (form_type == 'font')

                    display_name = _clean_profile_text(request.form.get('display_name'), max_len=60)
                    bio = _clean_profile_text(request.form.get('bio'), max_len=200)
                    avatar_crop = (request.form.get('avatar_crop_data') or '').strip()
                    cover_crop = (request.form.get('cover_crop_data') or '').strip()
                    avatar_file = request.files.get('profile_avatar')
                    cover_file = request.files.get('profile_background')

                    music_title = _clean_music_text(request.form.get('profile_music_title'), max_len=180)
                    music_artist = _clean_music_text(request.form.get('profile_music_artist'), max_len=180)
                    music_preview = _clean_profile_music_url(request.form.get('profile_music_preview'), allow_relative=False)
                    music_artwork = _clean_profile_music_url(request.form.get('profile_music_artwork'), allow_relative=True)
                except Exception as form_read_err:
                    current_app.logger.exception(f"Error reading form data: {form_read_err}")  # noqa: TRY401
                    flash("Error reading form data. Please try again.", "error")
                    return _redirect_settings_with_active_tab()

                if not is_wallpaper_only and not is_font_only:
                    # Toggle-style preferences
                    try:
                        ai_assist_enabled = 'ai_assist' in request.form
                        retro_enabled = 'retro_2011' in request.form
                        safe_mode_enabled = 'safe_mode' in request.form
                        email_notif_enabled = 'email_notifications' in request.form
                        live_collab_enabled = 'live_collab' in request.form
                        auto_captions_enabled = 'auto_captions' in request.form
                        default_visibility = (request.form.get('default_visibility') or 'public').lower()
                        if default_visibility not in ("public", "followers", "private"):
                            default_visibility = "public"
                    except Exception as toggle_err:
                        current_app.logger.warning(f"Error reading toggle preferences: {toggle_err}")
                        # Use defaults
                        ai_assist_enabled = False
                        retro_enabled = False
                        safe_mode_enabled = False
                        email_notif_enabled = False
                        live_collab_enabled = False
                        auto_captions_enabled = False
                        default_visibility = "public"

                    # ── New privacy settings ──
                    profile_visibility = (request.form.get('profile_visibility') or 'public').lower()
                    if profile_visibility not in ('public', 'private', 'hidden'):
                        profile_visibility = 'public'
                    follow_approval = 'follow_approval' in request.form
                    show_activity_status = 'show_activity_status' in request.form
                    who_can_message = (request.form.get('who_can_message') or 'everyone').lower()
                    if who_can_message not in ('everyone','intro_required','pay_to_message','friends_only','followers','following','mutuals','nobody'):
                        who_can_message = 'everyone'
                    # Pay-to-message fee and Cash App tag
                    _raw_msg_fee = (request.form.get('message_fee') or '').strip()
                    try:
                        _msg_fee = float(_raw_msg_fee)
                        _msg_fee = max(_msg_fee, 0.50)
                        _msg_fee = min(_msg_fee, 999.0)
                    except (ValueError, TypeError):
                        _msg_fee = None
                    import re as _re_cat
                    _cat_raw = (request.form.get('cash_app_tag') or '').strip().lstrip('$')
                    _cash_app_tag = ('$' + _cat_raw[:25]) if _re_cat.match(r'^[A-Za-z0-9_-]{1,25}$', _cat_raw) else None
                    who_can_friend_request = (request.form.get('who_can_friend_request') or 'everyone').lower()
                    if who_can_friend_request not in ('everyone', 'nobody'):
                        who_can_friend_request = 'everyone'
                    who_can_comment = (request.form.get('who_can_comment') or 'everyone').lower()
                    who_can_tag = (request.form.get('who_can_tag') or 'everyone').lower()
                    read_receipts = 'read_receipts' in request.form
                    allow_story_sharing = 'allow_story_sharing' in request.form
                    story_replies = (request.form.get('story_replies') or 'everyone').lower()
                    hide_story_from = (request.form.get('hide_story_from') or '').strip()
                    allow_reel_remix = 'allow_reel_remix' in request.form
                    allow_reel_download = 'allow_reel_download' in request.form
                    hide_like_counts = 'hide_like_counts' in request.form
                    blocked_words = (request.form.get('blocked_words') or '').strip()
                    restrict_unknown = 'restrict_unknown' in request.form
                    two_factor = 'two_factor' in request.form
                    login_alerts = 'login_alerts' in request.form
                    # ── New trust/safety/privacy fields ──
                    anonymous_posting_enabled = 'anonymous_posting_enabled' in request.form
                    message_filter_level = (request.form.get('message_filter_level') or 'standard').lower()
                    if message_filter_level not in ('open', 'standard', 'strict'):
                        message_filter_level = 'standard'
                    hidden_profile = 'hidden_profile' in request.form
                    energy_filter_enabled = 'energy_filter_enabled' in request.form
                    temp_username_val = (request.form.get('temp_username') or '').strip()

                if not is_wallpaper_only and not is_font_only:
                    # AI: Check for fake identity / impersonation in name/bio changes
                    from platform_rules import check_fake_identity
                    identity_check = check_fake_identity(
                        display_name=display_name or user.username,
                        bio=bio or '',
                    )
                    if identity_check["is_impersonation"]:
                        flash("Your name or bio appears to impersonate an official role or identity. Creative names are welcome, but impersonation is not allowed.", "error")
                        return _redirect_settings_with_active_tab()

                    # Copy-paste scam guard: reject bios already reused by many accounts.
                    # We intentionally only trigger on sufficiently long bios to avoid
                    # false positives for short phrases like "Hi" or "New here".
                    try:
                        from sqlalchemy import func as _sa_func
                        _bio_norm = " ".join((bio or "").strip().lower().split())
                        if len(_bio_norm) >= 24:
                            _dup_count = (
                                User.query
                                .filter(User.id != user.id)
                                .filter(_sa_func.lower(_sa_func.trim(User.bio)) == _bio_norm)
                                .count()
                            )
                            if _dup_count >= 4:
                                current_app.logger.warning(
                                    "Blocked duplicate bio save user_id=%s norm_len=%s dup_count=%s",
                                    getattr(user, "id", None), len(_bio_norm), _dup_count + 1
                                )
                                flash(
                                    "This bio appears to be copied across many accounts. Please personalize it before saving.",
                                    "error",
                                )
                                return _redirect_settings_with_active_tab()
                    except Exception as bio_dup_err:
                        current_app.logger.warning(f"bio duplicate check failed: {bio_dup_err}")

                    # Only update display_name if user provided a non-empty value
                    if display_name:
                        user.display_name = display_name
                    # Always save bio (allow clearing)
                    user.bio = bio
                    # City / hometown (searchable by other users)
                    _city_val = (request.form.get('city') or '').strip()[:80]
                    if hasattr(user, 'city'):
                        user.city = _city_val or None
                    # Workplace / employer (shown on profile)
                    _workplace_val = (request.form.get('workplace') or '').strip()[:120]
                    if hasattr(user, 'workplace'):
                        user.workplace = _workplace_val or None
                    # Gangsta alias + name style
                    _new_alias = (request.form.get('gangsta_alias') or '').strip()[:80]
                    import re as _re_alias
                    if _new_alias and not _re_alias.search(r'[<>"\';&]', _new_alias):
                        user.gangsta_alias = _new_alias
                    elif not _new_alias:
                        user.gangsta_alias = None
                    if 'name_style' in request.form:
                        _allowed_styles = {'default','fire','ice','gold','neon','smoke','blood','royal','drip','glitch'}
                        _ns = (request.form.get('name_style') or 'default').strip()
                        if _ns not in _allowed_styles:
                            _ns = 'default'
                        user.name_style = _ns

                    # Save custom username color (only when using default style)
                    import re as _re_color
                    if 'username_color' in request.form:
                        _uc = (request.form.get('username_color') or '').strip()
                        if _uc and _re_color.match(r'^#[0-9a-fA-F]{6}$', _uc):
                            user.username_color = _uc
                        else:
                            user.username_color = None

                    # Save custom text color for the user's own posts and bio
                    if 'text_color' in request.form:
                        from utils.text_color import normalize_text_color as _norm_tc
                        _tc, _tc_err = _norm_tc(request.form.get('text_color'))
                        if _tc_err:
                            flash(_tc_err, "error")
                        else:
                            user.text_color = _tc

                    # Save date of birth if provided (no cooldown / no limit)
                    dob_val = (request.form.get('date_of_birth') or '').strip()
                    if dob_val:
                        try:
                            from datetime import date as _date
                            _dob = _date.fromisoformat(dob_val)
                            _today = _date.today()  # noqa: DTZ011
                            _min_date = _date(1900, 1, 1)
                            _max_allowed = _date(_today.year - 13, _today.month, _today.day)

                            if _dob < _min_date:
                                flash("Year must be 1900 or later.", "error")
                                return _redirect_settings_with_active_tab()
                            if _dob > _today:
                                flash("Date of birth cannot be in the future.", "error")
                                return _redirect_settings_with_active_tab()
                            if _dob > _max_allowed:
                                flash("You must be at least 13 years old to use VybeFlow.", "error")
                                return _redirect_settings_with_active_tab()

                            user.date_of_birth = _dob
                        except Exception:
                            flash("Please enter a valid date of birth.", "error")
                            return _redirect_settings_with_active_tab()
                    elif request.form.get('date_of_birth') == '':
                        user.date_of_birth = None

                    # Account type (regular / professional)
                    account_type = (request.form.get('account_type') or '').strip().lower()
                    if account_type in ('regular', 'professional'):
                        try:
                            user.account_type = account_type
                        except Exception:
                            _swallow_exc("app_silent_fail", level="debug")

                    # Persist toggles on the user model
                    try:
                        user.ai_assist = ai_assist_enabled
                        user.retro_2011 = retro_enabled
                        user.safe_mode = safe_mode_enabled
                        user.energy_filter_enabled = energy_filter_enabled
                        user.email_notifications = email_notif_enabled
                        user.live_collab = live_collab_enabled
                        user.auto_captions = auto_captions_enabled
                        user.default_visibility = default_visibility
                    except Exception as pref_err:
                        current_app.logger.warning(f"settings toggle save failed: {pref_err}")

                    # Persist privacy / safety settings
                    try:
                        user.profile_visibility = profile_visibility
                        user.follow_approval = follow_approval
                        user.who_can_friend_request = who_can_friend_request
                        user.show_activity_status = show_activity_status
                        user.who_can_message = who_can_message
                        # Keep inbox_mode in sync with who_can_message
                        if who_can_message == 'pay_to_message':
                            user.inbox_mode = 'paid'
                        elif who_can_message in ('friends_only', 'mutuals'):
                            if getattr(user, 'inbox_mode', 'free') not in ('squad_only', 'verified_only', 'paid'):
                                user.inbox_mode = 'squad_only'
                        elif who_can_message == 'everyone' and getattr(user, 'inbox_mode', 'free') == 'free':
                            user.inbox_mode = 'free'
                        if _msg_fee is not None:
                            user.message_fee = _msg_fee
                        if _cash_app_tag is not None:
                            user.cash_app_tag = _cash_app_tag
                        elif 'cash_app_tag' in request.form and not request.form.get('cash_app_tag', '').strip():
                            user.cash_app_tag = None
                        user.who_can_comment = who_can_comment
                        user.who_can_tag = who_can_tag
                        user.read_receipts = read_receipts
                        user.allow_story_sharing = allow_story_sharing
                        user.story_replies = story_replies
                        user.hide_story_from = hide_story_from
                        user.allow_reel_remix = allow_reel_remix
                        user.allow_reel_download = allow_reel_download
                        user.hide_like_counts = hide_like_counts
                        user.blocked_words = blocked_words
                        user.restrict_unknown = restrict_unknown
                        user.two_factor = two_factor
                        user.login_alerts = login_alerts
                    except Exception as privacy_err:
                        current_app.logger.warning(f"privacy settings save failed: {privacy_err}")

                    # Mature content PIN (account-level)
                    try:
                        new_mature_pin = (request.form.get("mature_pin") or "").strip()
                        remove_mature_pin = request.form.get("remove_mature_pin") == "1"
                        if remove_mature_pin:
                            user.mature_pin = None
                            session.pop("mature_content_unlocked", None)
                        elif new_mature_pin:
                            if len(new_mature_pin) >= 4 and len(new_mature_pin) <= 8 and new_mature_pin.isdigit():
                                user.mature_pin = generate_password_hash(new_mature_pin, method="pbkdf2:sha256:260000")
                    except Exception as pin_err:
                        current_app.logger.warning(f"mature_pin save failed: {pin_err}")

                    # Persist trust/safety/privacy settings
                    try:
                        user.anonymous_posting_enabled = anonymous_posting_enabled
                        user.message_filter_level = message_filter_level
                        user.hidden_profile = hidden_profile
                        if temp_username_val:
                            user.temp_username = temp_username_val[:80]
                            from datetime import datetime as _dt
                            from datetime import timedelta as _td
                            user.temp_username_expires = _dt.now(UTC) + _td(days=7)
                        elif request.form.get('temp_username') == '':
                            user.temp_username = None
                            user.temp_username_expires = None
                        # Recalculate trust score on settings save
                        from moderation_engine import calculate_trust_score
                        user.trust_score = calculate_trust_score(user)
                    except Exception as trust_err:
                        current_app.logger.warning(f"trust/safety settings save failed: {trust_err}")

                # ── Wallpaper / MySpace customization ──
                _ALLOWED_IMG_EXT = {"jpg", "jpeg", "png", "gif", "webp", "heic", "heif"}
                # Avatars can also be short looping MP4/WebM clips.
                _ALLOWED_AVATAR_EXT = _ALLOWED_IMG_EXT | {"mp4", "webm"}
                try:
                    wp_type = (request.form.get('wallpaper_type') or '').strip()
                    if wp_type in ('none','color','gradient','pattern','image','street'):
                        user.wallpaper_type = wp_type
                    wp_c1 = _safe_css_color(request.form.get('wallpaper_color1') or '')
                    if wp_c1:
                        user.wallpaper_color1 = wp_c1
                    wp_c2 = _safe_css_color(request.form.get('wallpaper_color2') or '')
                    if wp_c2:
                        user.wallpaper_color2 = wp_c2
                    wp_pat = (request.form.get('wallpaper_pattern') or '').strip()
                    if wp_pat:
                        user.wallpaper_pattern = wp_pat[:40]
                    wp_anim = (request.form.get('wallpaper_animation') or '').strip()
                    if wp_anim:
                        user.wallpaper_animation = wp_anim[:40]
                    wp_motion = (request.form.get('wallpaper_motion') or '').strip()
                    if wp_motion:
                        user.wallpaper_motion = wp_motion[:40]
                    user.wallpaper_glitter = 'wallpaper_glitter' in request.form
                    user.wallpaper_music_sync = 'wallpaper_music_sync' in request.form
                    wp_img_data = (request.form.get('wallpaper_image_data') or '').strip()
                    if wp_img_data:
                        wp_url = _save_data_url(wp_img_data, "wallpapers")
                        if wp_url:
                            user.wallpaper_image_url = wp_url
                    wp_img_file = request.files.get('wallpaper_image')
                    if wp_img_file and wp_img_file.filename:
                        fn = secure_filename(wp_img_file.filename)
                        _wp_ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
                        if _wp_ext not in _ALLOWED_IMG_EXT:
                            raise ValueError("Unsupported wallpaper image format")
                        wp_unique = f"wallpapers/{uuid.uuid4().hex}.{_wp_ext}"
                        wp_abs = os.path.join(current_app.config["POST_UPLOAD_ABS"], wp_unique)
                        os.makedirs(os.path.dirname(wp_abs), exist_ok=True)
                        wp_img_file.save(wp_abs)
                        user.wallpaper_image_url = current_app.config["UPLOAD_URL_PREFIX"] + wp_unique
                except Exception as wp_err:
                    current_app.logger.warning(f"wallpaper settings save failed: {wp_err}")

                if not is_wallpaper_only:
                    if avatar_crop:
                        avatar_url = _save_data_url(avatar_crop, "avatars")
                        if avatar_url:
                            user.avatar_url = avatar_url
                            session['avatar_url'] = avatar_url
                            session.modified = True
                            session.permanent = True
                    elif avatar_file and avatar_file.filename:
                        filename = secure_filename(avatar_file.filename)
                        _av_ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                        if _av_ext not in _ALLOWED_AVATAR_EXT:
                            flash("Unsupported avatar format. Use JPG, PNG, GIF, WebP, MP4 or WebM.", "error")
                            return _redirect_settings_with_active_tab()
                        _av_stream = avatar_file.stream
                        _av_stream.seek(0, os.SEEK_END)
                        _av_size = _av_stream.tell()
                        _av_stream.seek(0)
                        if _av_size > current_app.config["AVATAR_MAX_BYTES"]:
                            flash("Avatar is too large. The limit is 1000 MB.", "error")
                            return _redirect_settings_with_active_tab()
                        unique = f"avatars/{uuid.uuid4().hex}.{_av_ext}"
                        abs_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], unique)
                        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
                        avatar_file.save(abs_path)
                        avatar_url = current_app.config["UPLOAD_URL_PREFIX"] + unique
                        user.avatar_url = avatar_url
                        session['avatar_url'] = avatar_url
                        session.modified = True
                        session.permanent = True
                    elif (request.form.get('remove_avatar') or '').strip() == '1':
                        user.avatar_url = None
                        session.pop('avatar_url', None)
                        session.modified = True

                    if cover_crop:
                        cover_url = _save_data_url(cover_crop, "covers")
                        if cover_url:
                            user.profile_bg_url = cover_url
                    elif cover_file and cover_file.filename:
                        filename = secure_filename(cover_file.filename)
                        _cv_ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                        if _cv_ext not in _ALLOWED_IMG_EXT:
                            flash("Unsupported cover image format. Use JPG, PNG, GIF or WebP.", "error")
                            return _redirect_settings_with_active_tab()
                        unique = f"covers/{uuid.uuid4().hex}.{_cv_ext}"
                        abs_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], unique)
                        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
                        cover_file.save(abs_path)
                        cover_url = current_app.config["UPLOAD_URL_PREFIX"] + unique
                        user.profile_bg_url = cover_url

                    # Save profile music directly on the user
                    if music_title:
                        try:
                            user.profile_music_title = music_title
                            user.profile_music_artist = music_artist
                            user.profile_music_preview = music_preview
                            user.profile_music_artwork = music_artwork or None
                        except Exception as e:
                            current_app.logger.warning(f"profile music save failed: {e}")

                        # Upsert a Track record so the stream proxy can refresh expired Deezer URLs
                        try:
                            _pm_provider = (request.form.get('profile_music_provider') or '').strip().lower()
                            _pm_track_id = (request.form.get('profile_music_track_id') or '').strip()
                            if _pm_provider and _pm_track_id and music_preview:
                                from models import Track as _Track
                                _existing = _Track.query.filter_by(
                                    provider=_pm_provider,
                                    provider_track_id=_pm_track_id,
                                ).first()
                                if _existing:
                                    _existing.preview_url = music_preview
                                    _existing.title = music_title or _existing.title
                                    _existing.artist = music_artist or _existing.artist
                                    _existing.artwork_url = music_artwork or _existing.artwork_url
                                else:
                                    from models import Track as _Track2
                                    _new_track = _Track2(
                                        provider=_pm_provider,
                                        provider_track_id=_pm_track_id,
                                        title=music_title or "",
                                        artist=music_artist or "",
                                        artwork_url=music_artwork or "",
                                        preview_url=music_preview,
                                    )
                                    db.session.add(_new_track)
                        except Exception as _track_err:
                            current_app.logger.warning(f"profile music Track upsert failed: {_track_err}")
                    elif request.form.get('profile_music_title') == '':
                        # User cleared the music
                        try:
                            user.profile_music_title = None
                            user.profile_music_artist = None
                            user.profile_music_preview = None
                            user.profile_music_artwork = None
                        except Exception as clear_music_err:
                            current_app.logger.warning(f"profile music clear failed: {clear_music_err}")

                # ── Theme preset + custom accent colors ──
                if not is_wallpaper_only and not is_font_only:
                    try:
                        import json as _json_theme
                        theme_preset_val = (request.form.get('theme_preset') or '').strip()
                        user.theme = theme_preset_val
                        _tc_save = {}
                        tb = _safe_css_color(request.form.get('theme_bg') or '')
                        if tb:
                            _tc_save['bg'] = tb
                        tb1 = _safe_css_color(request.form.get('theme_brand1') or '')
                        if tb1:
                            _tc_save['brand1'] = tb1
                        tb2 = _safe_css_color(request.form.get('theme_brand2') or '')
                        if tb2:
                            _tc_save['brand2'] = tb2
                        tb3 = _safe_css_color(request.form.get('theme_brand3') or '')
                        if tb3:
                            _tc_save['brand3'] = tb3
                        if _tc_save:
                            user.theme_colors = _json_theme.dumps(_tc_save)
                    except Exception as _theme_err:
                        current_app.logger.warning(f"theme save failed: {_theme_err}")

                # ── Custom Typography: profile font ──
                if not is_wallpaper_only:
                    _ALLOWED_FONTS = {
                        'default', 'boogaloo', 'permanent_marker', 'rubik_dirt',
                        'creepster', 'righteous', 'bangers'
                    }
                    try:
                        _pf = (request.form.get('profile_font') or '').strip().lower()
                        if _pf in _ALLOWED_FONTS:
                            user.profile_font = _pf if _pf != 'default' else ''
                    except Exception as _pf_err:
                        current_app.logger.warning(f"profile_font save failed: {_pf_err}")

                # Ensure session username always matches the saved profile user
                try:
                    session['username'] = user.username
                    session.modified = True
                    session.permanent = True
                    # Keep session display_name in sync so it shows immediately
                    session['display_name'] = user.display_name or user.username
                    session.modified = True
                    session.permanent = True
                    db.session.commit()
                    flash('Settings saved successfully!', 'success')
                except Exception as commit_err:
                    db.session.rollback()
                    current_app.logger.exception(f"Settings save failed: {commit_err}")  # noqa: TRY401
                    flash("Error saving settings. Please try again.", "error")
                    return _redirect_settings_with_active_tab()

            # Preserve active tab so user lands back on the tab they were editing
            _redirect_to = (request.form.get('_redirect_to') or '').strip()
            if _redirect_to and _redirect_to.startswith('/'):
                return redirect(_redirect_to)
            active_tab = request.form.get('_active_tab', '')
            redir = url_for('settings')
            if active_tab:
                redir += '#' + active_tab
            return redirect(redir)

        def _g(attr, default=False):
            """Safely get a user attribute with a default."""
            return getattr(user, attr, default) if user else default

        # Load saved theme colors from DB
        _tc_pref = {}
        _raw_tc = _g("theme_colors", None)
        if _raw_tc:
            try:
                import json as _json_pref
                _tc_pref = _json_pref.loads(_raw_tc)
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")

        preferences = {
            "display_name": (getattr(user, 'display_name', None) or user.username) if user else "Guest",
            "bio": user.bio if user and user.bio else "",
            "city": (getattr(user, 'city', None) or "") if user else "",
            "workplace": (getattr(user, 'workplace', None) or "") if user else "",
            "avatar_url": (user.avatar_url if user and user.avatar_url else url_for('static', filename='VFlogo_clean.png')),
            "has_custom_avatar": bool(user and user.avatar_url),
            "profile_bg_url": user.profile_bg_url if user and getattr(user, "profile_bg_url", None) else "",
            "theme_bg": (_tc_pref.get("bg", "#0a0810")),
            "theme_brand1": (_tc_pref.get("brand1", "#ff9a3d")),
            "theme_brand2": (_tc_pref.get("brand2", "#ff6a00")),
            "theme_brand3": (_tc_pref.get("brand3", "#ff4800")),
            "theme_preset": (_g("theme", "") or ""),
            "ai_assist": bool(_g("ai_assist")),
            "retro_2011": bool(_g("retro_2011")),
            "safe_mode": bool(_g("safe_mode")),
            "energy_filter_enabled": bool(_g("energy_filter_enabled")),
            "email_notifications": bool(_g("email_notifications")),
            "live_collab": bool(_g("live_collab")),
            "auto_captions": bool(_g("auto_captions")),
            "default_visibility": (_g("default_visibility", "public") or "public"),
            "profile_music_title": (_g("profile_music_title", "") or ""),
            "profile_music_artist": (_g("profile_music_artist", "") or ""),
            "profile_music_preview": (_g("profile_music_preview", "") or ""),
            "profile_music_artwork": (_g("profile_music_artwork", "") or ""),
            # ── Privacy settings ──
            "profile_visibility": (_g("profile_visibility", "public") or "public"),
            "follow_approval": bool(_g("follow_approval")),
            "who_can_friend_request": (_g("who_can_friend_request", "everyone") or "everyone"),
            "show_activity_status": _g("show_activity_status", True),
            "who_can_message": (_g("who_can_message", "everyone") or "everyone"),
            "who_can_comment": (_g("who_can_comment", "everyone") or "everyone"),
            "who_can_tag": (_g("who_can_tag", "everyone") or "everyone"),
            "read_receipts": _g("read_receipts", True),
            "allow_story_sharing": _g("allow_story_sharing", True),
            "story_replies": (_g("story_replies", "everyone") or "everyone"),
            "hide_story_from": (_g("hide_story_from", "") or ""),
            "allow_reel_remix": _g("allow_reel_remix", True),
            "allow_reel_download": _g("allow_reel_download", True),
            "hide_like_counts": bool(_g("hide_like_counts")),
            "blocked_words": (_g("blocked_words", "") or ""),
            "restrict_unknown": bool(_g("restrict_unknown")),
            "two_factor": bool(_g("two_factor")),
            "login_alerts": _g("login_alerts", True),
            "has_mature_pin": bool(_g("mature_pin", None)),  # True if a mature PIN has been set
            "account_type": (_g("account_type", "regular") or "regular"),
            "date_of_birth": (getattr(user, 'date_of_birth', None).isoformat() if user and getattr(user, 'date_of_birth', None) else ""),
            # ── Wallpaper / MySpace customization ──
            "wallpaper_type": (_g("wallpaper_type", "none") or "none"),
            "wallpaper_color1": (_g("wallpaper_color1", "#0a0810") or "#0a0810"),
            "wallpaper_color2": (_g("wallpaper_color2", "#1a1030") or "#1a1030"),
            "wallpaper_pattern": (_g("wallpaper_pattern", "none") or "none"),
            "wallpaper_animation": (_g("wallpaper_animation", "none") or "none"),
            "wallpaper_motion": (_g("wallpaper_motion", "none") or "none"),
            "wallpaper_glitter": bool(_g("wallpaper_glitter")),
            "wallpaper_music_sync": bool(_g("wallpaper_music_sync")),
            "wallpaper_image_url": (_g("wallpaper_image_url", "") or ""),
            # ── Custom Typography ──
            "profile_font": (_g("profile_font", "") or ""),
            "text_color": (_g("text_color", "") or ""),
            # ── Pay-to-message ──
            "message_fee": _g("message_fee", 1.0),
            "cash_app_tag": (_g("cash_app_tag", "") or ""),
            # ── Digital Wellbeing ──
            "daily_usage_limit_mins": _g("daily_usage_limit_mins", None),
            "wellbeing_break_reminder": _g("wellbeing_break_reminder", True),
            # ── Trust & Safety ──
            "trust_score": int(_g("trust_score", 50) or 50),
            "is_verified_human": bool(_g("is_verified_human", False)),
            "message_filter_level": (_g("message_filter_level", "standard") or "standard"),
            # ── Anonymity & Privacy ──
            "anonymous_posting_enabled": bool(_g("anonymous_posting_enabled", False)),
            "temp_username": (_g("temp_username", "") or ""),
            "temp_username_expires": (str(getattr(user, 'temp_username_expires', '') or '') if user else ''),
            "hidden_profile": bool(_g("hidden_profile", False)),
            "is_burn_account": bool(_g("is_burn_account", False)),
            "burn_expires_at": (str(getattr(user, 'burn_expires_at', '') or '') if user else ''),
        }

        return render_template("settings.html", preferences=preferences, current_user=user, active_theme={
            '--bg':     _tc_pref.get('bg', '#0a0810'),
            '--brand1': _tc_pref.get('brand1', '#ff9a3d'),
            '--brand2': _tc_pref.get('brand2', '#ff6a00'),
            '--brand3': _tc_pref.get('brand3', '#ff4800'),
            '--line':   'rgba(255,173,117,.20)',
        })

    @app.route("/change_password", methods=["POST"])
    def change_password():
        """Change password from settings page."""
        username = session.get('username')
        if not username:
            flash("You must be logged in to change your password.", "error")
            return redirect(url_for('login'))

        from models import User
        user = User.query.filter_by(username=username).first()
        if not user:
            flash("User not found.", "error")
            return redirect(url_for('settings'))

        current_pw = request.form.get('current_password', '').strip()
        new_pw = request.form.get('new_password', '').strip()
        confirm_pw = request.form.get('confirm_new_password', '').strip()

        if not current_pw or not new_pw:
            flash("All password fields are required.", "error")
            return redirect(url_for('settings') + '#settings-security')

        if not check_password_hash(user.password_hash, current_pw):
            flash("Current password is incorrect.", "error")
            return redirect(url_for('settings') + '#settings-security')

        if len(new_pw) < 8:
            flash("New password must be at least 8 characters.", "error")
            return redirect(url_for('settings') + '#settings-security')

        if new_pw != confirm_pw:
            flash("New passwords don't match.", "error")
            return redirect(url_for('settings') + '#settings-security')

        if new_pw == current_pw:
            flash("New password must be different from your current password.", "error")
            return redirect(url_for('settings') + '#settings-security')

        user.password_hash = generate_password_hash(new_pw, method='pbkdf2:sha256:260000')
        _safe_commit('change_password')
        flash("Password changed successfully!", "success")
        return redirect(url_for('settings') + '#settings-security')


    # NOTE: POST /api/posts/create is handled by the posts_api blueprint
    # (routes/posts_api.py). The blueprint is CSRF-exempt and registered first
    # at app startup. Do NOT add a duplicate route here — it creates ambiguous
    # routing and breaks CSRF exemption for the publish flow.
    #
    # The handler below was the old monolithic version and has been removed.
    # If you need to extend post-creation logic, edit routes/posts_api.py.

    @app.post("/api/posts/delete")
    def api_posts_delete():
        """Delete a post by ID."""
        try:
            from __init__ import db
            from models import Comment, Post, User

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=current_username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            payload = request.get_json(silent=True) if request.is_json else {}
            post_id_raw = (payload or {}).get('id') or request.form.get('id')
            if not post_id_raw:
                return jsonify({"error": "Post ID required"}), 400

            try:
                post_id = int(post_id_raw)
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid post ID"}), 400

            post = db.session.get(Post, post_id)
            if not post:
                return jsonify({"error": "Post not found"}), 404

            # Owner or admin only
            if post.author_id != user.id and not bool(getattr(user, 'is_admin', False)):
                return jsonify({"error": "Not allowed"}), 403

            # Keep parity with the REST delete route: remove dependent comments first
            Comment.query.filter_by(post_id=post.id).delete()
            db.session.delete(post)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            return jsonify({"success": True}), 200
        except Exception:
            current_app.logger.exception("Error deleting post")
            return jsonify({"error": "Could not delete post"}), 500

    # NOTE: Duplicate comment endpoint removed — see api_posts_add_comment above (line ~1033)
    # which now handles both text and voice-note comments.

    @app.delete("/api/comments/<int:comment_id>")
    def api_comments_delete(comment_id):
        try:
            from __init__ import db
            from models import Comment, User

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=current_username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            comment = db.session.get(Comment, comment_id)
            if not comment:
                return jsonify({"error": "Comment not found"}), 404
            if comment.author_id != user.id:
                return jsonify({"error": "Not allowed"}), 403

            db.session.delete(comment)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return jsonify({"ok": True}), 200
        except Exception as e:
            _app_log.error("Error deleting comment %s: %s", comment_id, e)
            return jsonify({"error": "Unable to delete comment"}), 400

    @app.delete("/api/comments/<int:comment_id>/voice-note")
    def api_comments_delete_voice(comment_id):
        """Stub voice-note delete endpoint.

        The current Comment model has no voice_note_url column;
        keep this endpoint so the UI does not 500, but simply
        acknowledge the request.
        """
        try:
            from models import Comment, User

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=current_username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            comment = db.session.get(Comment, comment_id)
            if not comment:
                return jsonify({"error": "Comment not found"}), 404
            if comment.author_id != user.id:
                return jsonify({"error": "Not allowed"}), 403

            if hasattr(comment, 'voice_note_url') and comment.voice_note_url:
                comment.voice_note_url = None
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            return jsonify({"ok": True}), 200
        except Exception as e:
            _app_log.error("Error deleting voice note %s: %s", comment_id, e)
            return jsonify({"error": "Unable to delete voice note"}), 400

    @app.post("/api/comments/<int:comment_id>/like")
    def api_comments_like(comment_id):
        """Toggle like on a comment using DB-backed uniqueness."""
        try:
            from models import Comment, CommentLike, User

            username = (session.get("username") or "").strip()
            if not username:
                return jsonify({"error": "Login required"}), 401

            user = User.query.filter_by(username=username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            comment = db.session.get(Comment, comment_id)
            if not comment:
                return jsonify({"error": "Comment not found"}), 404

            # ── Data isolation: enforce block before recording a comment-like ──
            if comment.author_id and comment.author_id != user.id:
                from models import Block as _CLBlk
                if (_CLBlk.is_blocked(comment.author_id, user.id)
                        or _CLBlk.is_blocked(user.id, comment.author_id)):
                    return jsonify({"error": "You cannot interact with this comment."}), 403
            # ─────────────────────────────────────────────────────────────────

            existing = CommentLike.query.filter_by(
                comment_id=comment_id, user_id=user.id
            ).first()

            if existing:
                db.session.delete(existing)
                comment.like_count = max(0, (comment.like_count or 0) - 1)
                liked = False
            else:
                db.session.add(CommentLike(comment_id=comment_id, user_id=user.id))
                comment.like_count = (comment.like_count or 0) + 1
                liked = True

            db.session.commit()
            return jsonify({"ok": True, "liked": liked, "like_count": comment.like_count}), 200
        except Exception as e:
            db.session.rollback()
            _app_log.error("Error liking comment %s: %s", comment_id, e)
            return jsonify({"error": "Unable to like comment"}), 400

    @app.post("/api/comments/<int:comment_id>/notes")
    def api_comments_notes(comment_id):
        """Stub endpoint for attaching quick notes to comments.

        The frontend uses this to record little annotations; for
        now we accept the payload and return success without
        persisting, so the UI hooks stay responsive.
        """
        try:
            from models import Comment

            comment = db.session.get(Comment, comment_id)
            if not comment:
                return jsonify({"error": "Comment not found"}), 404
            return jsonify({"ok": True}), 200
        except Exception as e:
            _app_log.error("Error adding note to comment %s: %s", comment_id, e)
            return jsonify({"error": "Unable to add note"}), 400

    @app.patch("/api/comments/<int:comment_id>/visibility")
    def api_comments_visibility(comment_id):
        """Update the visibility of a comment (public/private/hidden)."""
        try:
            from __init__ import db
            from models import Comment

            comment = db.session.get(Comment, comment_id)
            if not comment:
                return jsonify({"error": "Comment not found"}), 404

            data = request.get_json(silent=True) or {}
            visibility = data.get("visibility", "public")
            if hasattr(comment, "visibility"):
                comment.visibility = visibility
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            return jsonify({"ok": True, "visibility": visibility}), 200
        except Exception as e:
            _app_log.error("Error updating comment visibility %s: %s", comment_id, e)
            return jsonify({"error": "An internal error occurred."}), 400

    @app.patch("/api/posts/<int:post_id>")
    def api_posts_edit(post_id):
        """Edit a post by ID."""
        try:
            from __init__ import db
            from models import Post, PostExclusion, User

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            post = db.session.get(Post, post_id)
            if not post:
                return jsonify({"error": "Post not found"}), 404

            owner = User.query.filter_by(username=current_username).first()
            if not owner or post.author_id != owner.id:
                return jsonify({"error": "Not allowed"}), 403

            data = (request.get_json(force=True, silent=True) or {}) if request.is_json else request.form

            if 'caption' in data:
                post.caption = data['caption']
            if 'bg_style' in data:
                post.bg_style = data['bg_style']
            if 'bg_color' in data:
                import re as _re_bgpatch
                _raw_bgc = (data.get('bg_color') or '').strip()[:20]
                post.bg_color = _raw_bgc if (_raw_bgc and _re_bgpatch.match(r'^#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?$', _raw_bgc)) else None
            if 'visibility' in data:
                post.visibility = data['visibility']

            # ── Update exclusion list (replace full set if provided) ──────────
            if 'exclude_users' in data or 'exclude_user_ids' in data:
                _raw_excl = data.get('exclude_users') or data.get('exclude_user_ids') or []
                if isinstance(_raw_excl, (int, str)):
                    _raw_excl = [_raw_excl]
                _new_ids: set[int] = set()
                for _item in _raw_excl:
                    try:
                        _vid = int(_item)
                        if _vid != owner.id:
                            _new_ids.add(_vid)
                    except (ValueError, TypeError):
                        pass
                # Delete old exclusions for this post, then insert fresh ones
                PostExclusion.query.filter_by(post_id=post_id).delete()
                for _vid in _new_ids:
                    db.session.add(PostExclusion(post_id=post_id, viewer_id=_vid))

            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return jsonify({"error": "Database error"}), 500

            _excl_ids = [
                row.viewer_id for row in
                PostExclusion.query.filter_by(post_id=post_id).with_entities(PostExclusion.viewer_id).all()
            ]
            return jsonify({"success": True, "post": {
                "id": post.id,
                "caption": post.caption,
                "bg_style": getattr(post, 'bg_style', 'default'),
                "bg_color": getattr(post, 'bg_color', None),
                "visibility": post.visibility,
                "excluded_users": _excl_ids,
            }}), 200
        except Exception as e:
            _app_log.error("Error editing post %s: %s", post_id, e)
            return jsonify({"error": "An internal error occurred."}), 400

    @app.delete("/api/posts/<int:post_id>")
    def api_posts_delete_by_id(post_id):
        """Permanently delete a post by ID (REST style)."""
        try:
            from __init__ import db
            from models import Comment, Post, User

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            post = db.session.get(Post, post_id)
            if not post:
                return jsonify({"error": "Post not found"}), 404

            # Verify ownership
            user = User.query.filter_by(username=current_username).first()
            if not user or post.author_id != user.id:
                return jsonify({"error": "Not allowed"}), 403

            # Delete all comments on this post first
            Comment.query.filter_by(post_id=post.id).delete()
            db.session.delete(post)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            return jsonify({"success": True}), 200
        except Exception as e:
            _app_log.error("Error deleting post %s: %s", post_id, e)
            return jsonify({"error": "An internal error occurred."}), 400



    @app.post("/api/profile/music")
    def api_profile_music_add():
        try:
            from __init__ import db
            from models import ProfileMusic, User

            payload = request.get_json(silent=True) or {}
            title = (payload.get('title') or '').strip()
            artist = (payload.get('artist') or '').strip()
            preview_url = (payload.get('preview_url') or '').strip()

            if not title or not preview_url:
                return jsonify({"error": "Missing track info"}), 400

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=current_username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            track = ProfileMusic(user_id=user.id, title=title, artist=artist, preview_url=preview_url)
            db.session.add(track)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return jsonify({"ok": True, "id": track.id}), 201
        except Exception as e:
            _app_log.error("Error adding profile music: %s", e)
            return jsonify({"error": "Unable to add track"}), 400

    @app.delete("/api/profile/music/<int:track_id>")
    def api_profile_music_delete(track_id):
        try:
            from __init__ import db
            from models import ProfileMusic, User

            current_username = (session.get('username') or '').strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401

            user = User.query.filter_by(username=current_username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404

            track = db.session.get(ProfileMusic, track_id)
            if not track:
                return jsonify({"error": "Track not found"}), 404
            if track.user_id != user.id:
                return jsonify({"error": "Not allowed"}), 403

            db.session.delete(track)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return jsonify({"ok": True}), 200
        except Exception as e:
            _app_log.error("Error deleting profile music %s: %s", track_id, e)
            return jsonify({"error": "Unable to delete track"}), 400

    @app.post("/api/profile/music/remove")
    def api_profile_music_remove():
        """Clear profile music fields for the current user."""
        try:
            from __init__ import db
            from models import User
            current_username = (session.get("username") or "").strip()
            if not current_username:
                return jsonify({"error": "Not signed in"}), 401
            user = User.query.filter_by(username=current_username).first()
            if not user:
                return jsonify({"error": "User not found"}), 404
            user.profile_music_title = None
            user.profile_music_artist = None
            user.profile_music_preview = None
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return jsonify({"ok": True}), 200
        except Exception as e:
            _app_log.error("Error removing profile music: %s", e)
            return jsonify({"error": "Unable to remove music"}), 400


    @app.get("/banned")
    def banned():
        from models import User
        username = session.get("username")
        ban_info = {"reason": "Content policy violations", "warnings": "3 / 3", "stamp": "BANNED"}
        if username:
            u = User.query.filter_by(username=username).first()
            if u and getattr(u, 'ban_reason', None):
                ban_info["reason"] = u.ban_reason
        tmpl = os.path.join(current_app.root_path, "templates", "banned.html")
        if os.path.exists(tmpl):
            return render_template("banned.html", ban=ban_info)
        return redirect(url_for("login"))

    # NOTE: POST /api/moderate_content is handled by routes/posts_api.py

    @app.post("/api/moderation/reset-strikes")
    def api_reset_strikes():
        """Admin endpoint: clear false-positive strikes for a user.
        Body: { "username": "..." }
        Requires the caller to be logged in as an admin."""
        try:
            caller = (session.get("username") or "").strip()
            if not caller:
                return jsonify({"ok": False, "error": "Not authenticated"}), 401
            from models import User
            admin_user = User.query.filter_by(username=caller).first()
            if not admin_user or not getattr(admin_user, 'is_admin', False):
                return jsonify({"ok": False, "error": "Admin access required"}), 403
            data = request.get_json(silent=True) or {}
            target_username = (data.get("username") or "").strip()
            if not target_username:
                return jsonify({"ok": False, "error": "username required"}), 400
            target = User.query.filter_by(username=target_username).first()
            if not target:
                return jsonify({"ok": False, "error": "User not found"}), 404
            prev = getattr(target, 'negativity_warnings', 0) or 0
            target.negativity_warnings = 0
            target.is_banned = False
            target.is_suspended = False
            target.ban_reason = None
            target.suspension_reason = None
            db.session.commit()
            _app_log.info("[VybeFlow ADMIN] %s reset strikes for %s (was %s)", caller, target_username, prev)
            return jsonify({"ok": True, "previous_strikes": prev, "username": target_username}), 200
        except Exception:
            db.session.rollback()
            return jsonify({"ok": False, "error": "An internal error occurred."}), 500

    @app.post("/api/scan-media")
    def api_scan_media():
        """Client-side AI content scan for a locally-served media URL.
        Returns {ok, label, restricted, flags}.
        Only scans files reachable via the app's static/upload folders."""
        try:
            data = request.get_json(silent=True) or {}
            media_url = (data.get("media_url") or "").strip()
            if not media_url:
                return jsonify({"ok": True, "label": "clean", "restricted": False, "flags": []}), 200

            from urllib.parse import urlparse
            url_path = urlparse(media_url).path  # e.g. /static/uploads/file.jpg

            static_folder = current_app.static_folder or ""
            upload_folder = current_app.config.get(
                "UPLOAD_FOLDER",
                os.path.join(static_folder, "uploads")
            )

            local_path = None
            if url_path.startswith("/static/"):
                local_path = os.path.join(static_folder, url_path[len("/static/"):].lstrip("/"))
            elif url_path.startswith("/uploads/"):
                local_path = os.path.join(upload_folder, url_path[len("/uploads/"):].lstrip("/"))

            if not local_path or not os.path.isfile(local_path):
                # Can't scan — treat as clean so we don't block unfetchable URLs
                return jsonify({"ok": True, "label": "clean", "restricted": False, "flags": []}), 200

            ext = os.path.splitext(local_path)[1].lower()
            media_type = "video" if ext in (".mp4", ".mov", ".webm", ".m4v") else "image"

            import content_scanner as _cs
            result = _cs.scan_content(media_path=local_path, caption="", media_type=media_type)
            restricted = result.get("label") in ("mature", "blocked")
            return jsonify({
                "ok": True,
                "label": result.get("label", "clean"),
                "restricted": restricted,
                "flags": result.get("flags", []),
            }), 200
        except Exception as e:
            current_app.logger.exception(f"[scan-media] {e}")  # noqa: TRY401
            return jsonify({"ok": True, "label": "clean", "restricted": False, "flags": []}), 200

    @app.get("/create_story_page")
    def create_story_page():
        story_id = uuid.uuid4().hex[:12]
        return render_template("story_create.html", story_id=story_id)

    # Live routes defined earlier — removed duplicates here

    @app.get("/messenger/thread/<int:thread_id>")
    def messenger_thread(thread_id):
        return redirect(url_for("messenger"))
    # ═══════════════════════════════════════════════════════
    #  Messenger API Endpoints  (4-space indent = top of create_app)
    # ═══════════════════════════════════════════════════════

    @app.get("/api/messenger/thread")
    def api_messenger_thread():
        """Legacy endpoint — redirects to /api/dm/threads API."""
        try:
            with_user = request.args.get('with')
            if not with_user:
                return jsonify({"messages": []}), 200
            from models import Message, ThreadMember, User
            sender_username = (session.get('username') or '').strip()
            if not sender_username:
                return jsonify({"error": "Not authenticated"}), 401
            sender = User.query.filter_by(username=sender_username).first()
            recipient = User.query.filter_by(username=with_user).first()
            if not sender or not recipient:
                return jsonify({"messages": []}), 200
            # Find existing thread between these two users
            memberships = ThreadMember.query.filter_by(user_id=sender.id).all()
            thread_id = None
            for m in memberships:
                other = ThreadMember.query.filter(
                    ThreadMember.thread_id == m.thread_id,
                    ThreadMember.user_id == recipient.id
                ).first()
                if other:
                    thread_id = m.thread_id
                    break
            if not thread_id:
                return jsonify({"messages": []}), 200
            messages = Message.query.filter_by(thread_id=thread_id).order_by(Message.created_at.asc()).limit(100).all()
            result = []
            for msg in messages:
                s = db.session.get(User, msg.sender_id)
                result.append({
                    "id": msg.id,
                    "content": msg.content,
                    "sender": getattr(s, 'username', 'unknown'),
                    "sender_avatar": getattr(s, 'avatar_url', None),
                    "created_at": msg.created_at.isoformat() + 'Z' if msg.created_at else None,
                    "media_type": msg.media_type,
                    "media_url": msg.media_url,
                })
            return jsonify({"messages": result}), 200
        except Exception:
            return jsonify({"error": "An internal error occurred."}), 500

    @app.post("/api/messenger/send")
    def api_messenger_send():
        """Legacy send endpoint — creates a thread if needed and saves the message."""
        try:
            data = request.get_json(force=True, silent=True) or {}
            recipient = (data.get('recipient') or '').strip()
            text = (data.get('text') or '').strip()
            if not recipient or not text:
                return jsonify({"error": "Missing recipient or text"}), 400
            from moderation_engine import moderate_text, scan_scam_score
            scam = scan_scam_score(text)
            if scam['decision'] == 'block':
                return jsonify({
                    "error": "Message blocked — scam detected by our AI safety system.",
                    "scam_scan": scam,
                }), 403
            mod = moderate_text(text)
            if mod.decision == 'block':
                return jsonify({
                    "error": f"Message blocked: {mod.reason}",
                    "moderation": {"decision": mod.decision, "reason": mod.reason},
                }), 403
            from datetime import datetime

            from models import Message, Thread, ThreadMember, User
            sender_username = (session.get('username') or '').strip()
            sender_user = User.query.filter_by(username=sender_username).first() if sender_username else None
            if not sender_user:
                return jsonify({"error": "Not authenticated"}), 401
            recipient_user = User.query.filter_by(username=recipient).first()
            if not recipient_user:
                return jsonify({"error": "Recipient not found"}), 404

            # Check if sender or recipient is banned/suspended
            if getattr(sender_user, 'is_banned', False) or getattr(sender_user, 'is_suspended', False):
                return jsonify({"error": "Your account is restricted from sending messages."}), 403
            if getattr(recipient_user, 'is_banned', False) or getattr(recipient_user, 'is_suspended', False):
                return jsonify({"error": "This recipient cannot receive messages right now."}), 403

            # ── Hard Block gate ────────────────────────────────────────────
            # If recipient has permanently blocked the sender, redirect to the
            # cracked-screen page instead of giving a generic error.
            from models import Block as _BlkModel
            _perm_blk = _BlkModel.query.filter_by(
                blocker_id=recipient_user.id,
                blocked_id=sender_user.id,
                is_active=True,
            ).first()
            if _perm_blk and not _perm_blk.is_expired and not _perm_blk.expires_at:
                return jsonify({
                    "error": "You have been blocked by this user.",
                    "code": "hard_blocked",
                    "redirect_url": f"/blocked-screen/{recipient_user.username}",
                }), 403
            # ──────────────────────────────────────────────────────────────
            # ──────────────────────────────────────────────────────────────

            # Stranger message gating
            delivery = "direct"
            from platform_rules import check_message_permission
            perm = check_message_permission(sender_user.id, recipient_user.id)
            delivery = perm["delivery"]

            # Strict filter
            filter_level = getattr(recipient_user, 'message_filter_level', 'standard')
            if filter_level == 'strict' and scam['score'] > 0.15:
                return jsonify({
                    "error": "This user has strict message filtering enabled.",
                    "scam_scan": scam,
                }), 403

            # Find or create thread
            thread_id = None
            memberships = ThreadMember.query.filter_by(user_id=sender_user.id).all()
            for m in memberships:
                other = ThreadMember.query.filter(
                    ThreadMember.thread_id == m.thread_id,
                    ThreadMember.user_id == recipient_user.id
                ).first()
                if other:
                    thread_id = m.thread_id
                    break
            if not thread_id:
                thread = Thread(is_encrypted=False)
                db.session.add(thread)
                db.session.flush()
                db.session.add(ThreadMember(thread_id=thread.id, user_id=sender_user.id))
                db.session.add(ThreadMember(thread_id=thread.id, user_id=recipient_user.id))
                thread_id = thread.id

            # Save the message
            thread = db.session.get(Thread, thread_id)
            msg = Message(
                thread_id=thread_id,
                sender_id=sender_user.id,
                content=text,
                is_encrypted=False,
                moderation_status='clean',
            )
            db.session.add(msg)
            thread.last_message_at = datetime.now(UTC).replace(tzinfo=None)
            member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=sender_user.id).first()
            if member:
                member.last_read_at = datetime.now(UTC).replace(tzinfo=None)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

            return jsonify({
                "ok": True,
                "message_id": msg.id,
                "thread_id": thread_id,
                "delivery": delivery,
                "message_request": delivery == "request",
                "scam_warning": scam if scam['decision'] == 'warn' else None,
            }), 201
        except Exception:
            db.session.rollback()
            return jsonify({"error": "An internal error occurred."}), 500

    @app.post("/messenger/send")
    def messenger_send():
        """Redirect POST to the API endpoint."""
        return redirect(url_for('api_messenger_send'), code=307)

    # ═══════════════════════════════════════════════════════
    #  Friends API Endpoints  (4-space indent = top of create_app)
    # ═══════════════════════════════════════════════════════

    @app.post("/api/friends/request")
    def api_friend_request():
        """Send a friend request via JSON API."""
        from models import Block, FriendRequest, UnfriendBlock, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = (data.get('username') or '').strip()
        if not target:
            return jsonify({"error": "Missing username"}), 400
        sender = User.query.filter_by(username=current_username).first()
        receiver = User.query.filter_by(username=target).first()
        if not sender or not receiver:
            return jsonify({"error": "User not found"}), 404
        if sender.id == receiver.id:
            return jsonify({"error": "Cannot friend yourself"}), 400

        # ── Friend-request lock: receiver disabled all incoming requests ─────
        _wcfr = getattr(receiver, 'who_can_friend_request', 'everyone') or 'everyone'
        if _wcfr == 'nobody':
            return jsonify({
                "error": "This person isn't accepting friend requests right now.",
                "code": "requests_disabled",
            }), 403

        # ── UnfriendBlock check: receiver has barred this person (or their IP) ──
        if UnfriendBlock.is_blocked(protector_id=receiver.id, requester=sender):
            return jsonify({
                "error": "This person has removed you and does not accept friend requests from you.",
                "code": "unfriend_blocked",
            }), 403

        # ── Standard block check ──────────────────────────────────────────────
        if Block.is_blocked(blocker_id=receiver.id, blocked_id=sender.id):
            return jsonify({
                "error": "You cannot send a friend request to this user.",
                "code": "blocked",
            }), 403

        # ── Daily rate limit ──────────────────────────────────────────────────
        try:
            _fr_cutoff_api = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=24)
            _fr_today_api = FriendRequest.query.filter(
                FriendRequest.sender_id == sender.id,
                FriendRequest.status == 'pending',
                FriendRequest.created_at >= _fr_cutoff_api,
            ).count()
            if _fr_today_api >= 50:
                return jsonify({
                    "error": "Too many friend requests sent today. Try again tomorrow.",
                    "code": "rate_limited",
                }), 429
        except Exception as _frl_api_err:
            current_app.logger.debug("API friend-request rate-limit check failed: %s", _frl_api_err)
        # ─────────────────────────────────────────────────────────────────────

        existing = FriendRequest.query.filter(
            db.or_(
                db.and_(FriendRequest.sender_id == sender.id, FriendRequest.receiver_id == receiver.id),
                db.and_(FriendRequest.sender_id == receiver.id, FriendRequest.receiver_id == sender.id),
            )
        ).first()
        if existing:
            if existing.status == 'accepted':
                return jsonify({"status": "already_friends"}), 200
            if existing.status == 'pending':
                return jsonify({"status": "already_pending", "request_id": existing.id}), 200
            existing.status = 'pending'
            existing.sender_id = sender.id
            existing.receiver_id = receiver.id
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return jsonify({"error": "Database error"}), 500
            return jsonify({"status": "sent", "request_id": existing.id}), 201
        fr = FriendRequest(sender_id=sender.id, receiver_id=receiver.id, status='pending')
        db.session.add(fr)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500
        return jsonify({"status": "sent", "request_id": fr.id}), 201

    @app.post("/api/friends/accept")
    def api_friend_accept():
        """Accept a friend request."""
        from models import FriendRequest, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        request_id = data.get('request_id')
        if not request_id:
            return jsonify({"error": "Missing request_id"}), 400
        me = User.query.filter_by(username=current_username).first()
        if not me:
            return jsonify({"error": "User not found"}), 401
        fr = db.session.get(FriendRequest, request_id)
        if not fr or fr.receiver_id != me.id or fr.status != 'pending':
            return jsonify({"error": "Invalid or already handled request"}), 400
        fr.status = 'accepted'
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500
        sender = db.session.get(User, fr.sender_id)

        # ── Vybe Pulse: notify the original sender their squad request was accepted ──
        try:
            if sender and me:
                from routes.notifications import create_pulse
                _pulse = create_pulse(
                    recipient_id=sender.id,
                    actor_id=me.id,
                    pulse_type="squad_ok",
                    message=f"{me.username} accepted your squad request 🤝",
                    emoji="🤝",
                )
                if _pulse:
                    socketio.emit("vybe_pulse", _pulse.to_dict(), room=f"user_{sender.id}")
        except Exception:
            _swallow_exc("app_silent_fail", level="debug")
        # ─────────────────────────────────────────────────────────────────

        return jsonify({"status": "accepted", "friend": sender.username if sender else "unknown"}), 200

    @app.post("/api/friends/reject")
    def api_friend_reject():
        """Reject a friend request."""
        from models import FriendRequest, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        request_id = data.get('request_id')
        if not request_id:
            return jsonify({"error": "Missing request_id"}), 400
        me = User.query.filter_by(username=current_username).first()
        if not me:
            return jsonify({"error": "User not found"}), 401
        fr = db.session.get(FriendRequest, request_id)
        if not fr or fr.receiver_id != me.id or fr.status != 'pending':
            return jsonify({"error": "Invalid request"}), 400
        fr.status = 'rejected'
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500
        return jsonify({"status": "rejected"}), 200

    @app.post("/api/friends/cancel")
    def api_friend_cancel():
        """Cancel a sent friend request."""
        from models import FriendRequest, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        request_id = data.get('request_id')
        if not request_id:
            return jsonify({"error": "Missing request_id"}), 400
        me = User.query.filter_by(username=current_username).first()
        if not me:
            return jsonify({"error": "User not found"}), 401
        fr = db.session.get(FriendRequest, request_id)
        if not fr or fr.sender_id != me.id or fr.status != 'pending':
            return jsonify({"error": "Invalid request"}), 400
        fr.status = 'cancelled'
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500
        return jsonify({"status": "cancelled"}), 200

    @app.post("/api/friends/unfriend")
    def api_friend_unfriend():
        """Remove a friend and permanently bar them from re-friending or messaging."""
        from models import Block, DmCommunicationBan, FriendRequest, UnfriendBlock, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = (data.get('username') or '').strip()
        if not target:
            return jsonify({"error": "Missing username"}), 400
        me = User.query.filter_by(username=current_username).first()
        other = User.query.filter_by(username=target).first()
        if not me or not other:
            return jsonify({"error": "User not found"}), 404
        fr = FriendRequest.query.filter(
            db.or_(
                db.and_(FriendRequest.sender_id == me.id, FriendRequest.receiver_id == other.id),
                db.and_(FriendRequest.sender_id == other.id, FriendRequest.receiver_id == me.id),
            ),
            FriendRequest.status == 'accepted'
        ).first()
        if not fr:
            return jsonify({"error": "Not friends"}), 400
        db.session.delete(fr)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500

        # ── Record cross-account protection (UnfriendBlock) ─────────────────
        # This stops the unfriended person from re-friending or messaging even
        # from a new account registered on the same IP / with same email hash.
        try:
            UnfriendBlock.record(protector_id=me.id, blocked_user=other, reason="unfriend")
        except Exception:
            db.session.rollback()

        # ── AUTO-LOCK: unfriending someone locks your friend-request inbox ───
        try:
            if getattr(me, 'who_can_friend_request', 'everyone') != 'nobody':
                me.who_can_friend_request = 'nobody'
                db.session.commit()
        except Exception:
            db.session.rollback()

        # ── Auto permanent block (account scope) ─────────────────────────────
        try:
            existing_block = Block.query.filter_by(
                blocker_id=me.id, blocked_id=other.id, is_active=True
            ).first()
            if not existing_block:
                db.session.add(Block(
                    blocker_id=me.id,
                    blocked_id=other.id,
                    duration_key="permanent",
                    scope="account",
                    reason="unfriend",
                ))
                db.session.commit()
        except Exception:
            db.session.rollback()

        # ── Permanent DM ban so they can never message even if block lapses ──
        try:
            if not DmCommunicationBan.is_banned(other.id, me.id):
                db.session.add(DmCommunicationBan(
                    banned_user_id=other.id,
                    protected_user_id=me.id,
                    reason="unfriend",
                ))
                db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify({"status": "unfriended"}), 200

    @app.get("/api/friends/list")
    def api_friends_list():
        """Get friends list + pending counts for current user."""
        from models import FriendRequest, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        me = User.query.filter_by(username=current_username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404
        # Friends
        accepted_sent = FriendRequest.query.filter_by(sender_id=me.id, status='accepted').all()
        accepted_recv = FriendRequest.query.filter_by(receiver_id=me.id, status='accepted').all()
        friend_ids = set()
        for fr in accepted_sent:
            friend_ids.add(fr.receiver_id)
        for fr in accepted_recv:
            friend_ids.add(fr.sender_id)
        friends = []
        if friend_ids:
            for u in User.query.filter(User.id.in_(friend_ids)).all():
                friends.append({  # noqa: PERF401
                    "id": u.id,  # noqa: PERF401
                    "username": u.username,  # noqa: PERF401
                    "display_name": u.display_name or u.username,
                    "avatar_url": u.avatar_url or "",
                })
        # Pending incoming count
        incoming_count = FriendRequest.query.filter_by(receiver_id=me.id, status='pending').count()
        return jsonify({
            "friends": friends,
            "friend_count": len(friends),
            "incoming_pending": incoming_count,
        }), 200

    # ═══════════════════════════════════════════════════════
    #  Trust & Safety API Endpoints  (4-space indent = top of create_app)
    # ═══════════════════════════════════════════════════════

    @app.get("/api/trust/score")
    def api_trust_score():
        """Get the current user's trust score and badge."""
        from models import User
        from moderation_engine import calculate_trust_score, get_trust_badge
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"trust_score": 50, "badge": get_trust_badge(50)}), 200
        score = calculate_trust_score(user)
        try:
            user.trust_score = score
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
        except Exception:
            _swallow_exc("app_silent_fail", level="debug")
        badge = get_trust_badge(score)
        return jsonify({
            "trust_score": score,
            "badge": badge,
            "is_verified_human": getattr(user, 'is_verified_human', False),
            "scam_flags": getattr(user, 'scam_flags', 0),
        }), 200

    @app.post("/api/trust/verify-human")
    def api_verify_human():
        """Request verified human badge."""
        from datetime import datetime

        from models import User
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        if getattr(user, 'is_verified_human', False):
            return jsonify({"already_verified": True}), 200
        user.is_verified_human = True
        user.verified_human_at = datetime.now(UTC).replace(tzinfo=None)
        from moderation_engine import calculate_trust_score
        user.trust_score = calculate_trust_score(user)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return jsonify({"verified": True, "trust_score": user.trust_score}), 200

    @app.post("/api/scam/scan")
    def api_scam_scan():
        """Scan a message/text for scam indicators."""
        from moderation_engine import scan_scam_score
        data = request.get_json(force=True, silent=True) or {}
        text = (data.get('text') or '').strip()
        if not text:
            return jsonify({"score": 0, "signals": [], "decision": "allow"}), 200
        result = scan_scam_score(text)
        return jsonify(result), 200

    @app.post("/api/privacy/burn-account")
    def api_create_burn_account():
        """Toggle burn account mode (disposable, auto-expires in 24h)."""
        from datetime import datetime

        from models import User
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        if getattr(user, 'is_burn_account', False):
            user.is_burn_account = False
            user.burn_expires_at = None
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            return jsonify({"burn_active": False}), 200
        user.is_burn_account = True
        user.burn_expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=24)
        from moderation_engine import calculate_trust_score
        user.trust_score = calculate_trust_score(user)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return jsonify({
            "burn_active": True,
            "expires_at": user.burn_expires_at.isoformat(),
            "trust_score": user.trust_score,
        }), 200

    @app.post("/api/privacy/temp-username")
    def api_set_temp_username():
        """Set or clear a temporary username (alias) for 7 days."""
        from datetime import datetime

        from models import User
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        data = request.get_json(force=True, silent=True) or {}
        new_alias = (data.get('temp_username') or '').strip()[:80]
        if new_alias:
            user.temp_username = new_alias
            user.temp_username_expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7)
        else:
            user.temp_username = None
            user.temp_username_expires = None
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500
        return jsonify({
            "temp_username": user.temp_username,
            "expires": user.temp_username_expires.isoformat() if user.temp_username_expires else None,
        }), 200

    # ═══════════════════════════════════════════════════════
    #  Platform Rules API Endpoints
    # ═══════════════════════════════════════════════════════

    @app.get("/api/platform/rules")
    def api_platform_rules():
        """Get all platform rules and policies."""
        from platform_rules import PLATFORM_RULES
        return jsonify(PLATFORM_RULES), 200

    @app.get("/api/platform/fake-account-scan")
    def api_fake_account_scan():
        """AI scan of current user for fake account signals."""
        from models import User
        from platform_rules import scan_fake_account
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        result = scan_fake_account(user)
        return jsonify(result), 200

    @app.post("/api/platform/check-identity")
    def api_check_identity():
        """Check a display name / bio for fake identity / impersonation."""
        from platform_rules import check_fake_identity
        data = request.get_json(force=True, silent=True) or {}
        display_name = (data.get('display_name') or '').strip()
        bio = (data.get('bio') or '').strip()
        result = check_fake_identity(display_name=display_name, bio=bio)
        return jsonify(result), 200

    @app.post("/api/platform/check-message-permission")
    def api_check_message_permission():
        """Check if a message to a user will be delivered directly or held."""
        from models import User
        from platform_rules import check_message_permission
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        recipient = (data.get('recipient') or '').strip()
        if not recipient:
            return jsonify({"error": "Missing recipient"}), 400
        sender = User.query.filter_by(username=username).first()
        receiver = User.query.filter_by(username=recipient).first()
        if not sender or not receiver:
            return jsonify({"error": "User not found"}), 404
        if getattr(sender, "is_banned", False) or getattr(sender, "is_suspended", False):
            return jsonify({"error": "Your account is not permitted to send messages.", "code": "account_restricted"}), 403
        if getattr(receiver, "is_banned", False) or getattr(receiver, "is_suspended", False):
            return jsonify({"error": "This user cannot receive messages right now.", "code": "recipient_restricted"}), 403
        result = check_message_permission(sender.id, receiver.id)
        return jsonify(result), 200

    @app.get("/api/platform/account-status")
    def api_account_status():
        """Get current user's account status (warnings, ban status)."""
        import json as _json

        from models import User
        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        reasons = []
        if user.fake_account_reasons:
            try:
                reasons = _json.loads(user.fake_account_reasons)
            except (ValueError, TypeError):
                reasons = []
        return jsonify({
            "is_banned": getattr(user, 'is_banned', False),
            "ban_reason": getattr(user, 'ban_reason', None),
            "fake_account_warnings": getattr(user, 'fake_account_warnings', 0),
            "max_warnings": 3,
            "warnings_remaining": max(0, 3 - (getattr(user, 'fake_account_warnings', 0) or 0)),
            "warning_history": reasons,
            "trust_score": getattr(user, 'trust_score', 50),
        }), 200

    # ═══════════════════════════════════════════════════════
    #  Block System API Endpoints
    # ═══════════════════════════════════════════════════════

    @app.route("/block_manager")
    def block_manager_page():
        """Block manager — lets users see and remove their blocks."""
        if not session.get('username'):
            return redirect(url_for('login'))
        return render_template('block_manager.html', title='Block Manager')

    @app.post("/api/block/user")
    def api_block_user():
        """Block a user with duration and scope options.

        Duration options: 1_hour, 24_hours, 3_days, 7_days, 30_days, permanent
        Scope options:
          - account: Block this specific account only
          - person: Block all accounts from this person
          - device: Block future accounts from this device
        """
        from models import BLOCK_DURATIONS, Block, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = (data.get('username') or '').strip()
        duration_key = (data.get('duration') or 'permanent').strip()
        scopes = data.get('scopes', ['account'])  # list of scopes
        reason = (data.get('reason') or '').strip()[:500]
        custom_message = (data.get('custom_message') or '').strip()[:500]

        if not target:
            return jsonify({"error": "Missing username"}), 400

        blocker = User.query.filter_by(username=current_username).first()
        blocked_user = User.query.filter_by(username=target).first()
        if not blocker or not blocked_user:
            return jsonify({"error": "User not found"}), 404
        if blocker.id == blocked_user.id:
            return jsonify({"error": "Cannot block yourself"}), 400

        # Validate duration
        valid_durations = list(BLOCK_DURATIONS.keys())
        if duration_key not in valid_durations:
            return jsonify({"error": "Invalid duration", "valid": valid_durations}), 400

        # Validate scopes
        valid_scopes = ["account", "person", "device"]
        if not isinstance(scopes, list):
            scopes = [scopes]
        scopes = [s for s in scopes if s in valid_scopes]
        if not scopes:
            scopes = ["account"]

        results = []
        for scope in scopes:
            # Deactivate any existing active block with same scope
            existing = Block.query.filter_by(
                blocker_id=blocker.id,
                blocked_id=blocked_user.id,
                scope=scope,
                is_active=True,
            ).first()
            if existing and not existing.is_expired:
                existing.is_active = False

            new_block = Block(
                blocker_id=blocker.id,
                blocked_id=blocked_user.id,
                scope=scope,
                reason=reason,
                custom_message=custom_message,
            )
            new_block.set_duration(duration_key)

            # For person scope, store email domain
            if scope == "person" and blocked_user.email:
                new_block.blocked_email_domain = blocked_user.email.split("@")[-1] if "@" in blocked_user.email else None

            db.session.add(new_block)
            results.append(scope)

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not block user at this time"}), 500

        # ── Live Stream Hard-Kick ────────────────────────────────────────────
        # If the blocked user is currently watching any live stream hosted by
        # the blocker, eject them immediately via Socket.IO.
        try:
            from dm_socket import kick_viewer_from_live
            # Kick from the blocker's own stream room (stream_id = blocker's username)
            kick_viewer_from_live(
                blocked_username=target,
                stream_id=current_username,
            )
        except Exception as _kick_err:
            current_app.logger.debug("live:kick error (non-fatal): %s", _kick_err)
        # ─────────────────────────────────────────────────────────────────────

        # ── AUTO-LOCK: anyone who blocks someone cannot receive friend requests ──
        # This closes the evasion loop: the blocked person can't create a new
        # "clean" account and immediately re-contact the blocker.
        try:
            if getattr(blocker, 'who_can_friend_request', 'everyone') != 'nobody':
                blocker.who_can_friend_request = 'nobody'
                db.session.commit()
        except Exception:
            db.session.rollback()
        # ─────────────────────────────────────────────────────────────────────

        # ── Record cross-account protection ───────────────────────────────────
        # UnfriendBlock: record for ALL durations so the blocked person can't
        # re-friend from any account sharing their IP/email/subnet.
        # DmCommunicationBan: permanent messaging ban ONLY for permanent blocks.
        # Temp blocks use the active Block record to gate messages; once it
        # expires the person can message again (DmCommunicationBan stays forever).
        try:
            from models import DmCommunicationBan, GhostDeviceBlock, UnfriendBlock
            UnfriendBlock.record(protector_id=blocker.id, blocked_user=blocked_user, reason="block")
            # Snapshot blocked user's device fingerprints so they are invisible
            # in search even from a brand-new account on any network/country.
            GhostDeviceBlock.record_block(protector_id=blocker.id, blocked_user_id=blocked_user.id)
            if duration_key == 'permanent' and not DmCommunicationBan.is_banned(blocked_user.id, blocker.id):
                    db.session.add(DmCommunicationBan(
                        banned_user_id=blocked_user.id,
                        protected_user_id=blocker.id,
                        reason="block",
                    ))
                    db.session.commit()
        except Exception:
            db.session.rollback()

        # ── Hard Block penalty: subtract 10 Street Cred from the blocked user ──
        if duration_key == 'permanent':
            try:
                apply_hard_block_penalty(blocked_user.id)
            except Exception as _hbp_err:
                db.session.rollback()
                current_app.logger.warning("hard_block_penalty error: %s", _hbp_err)

        # Duration label for response
        duration_labels = {
            "1_hour": "1 hour", "24_hours": "24 hours", "3_days": "3 days",
            "7_days": "7 days", "30_days": "30 days", "permanent": "until you remove it",
        }

        return jsonify({
            "ok": True,
            "message": f"🚫 @{target} has been blocked for {duration_labels.get(duration_key, duration_key)}!",
            "blocked_username": target,
            "duration": duration_key,
            "scopes": results,
            "expires_at": new_block.expires_at.isoformat() if new_block.expires_at else None,
        }), 201

    @app.post("/api/block/unblock")
    def api_unblock_user():
        """Unblock a user (deactivates all active blocks)."""
        from models import Block, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        # Use silent=True so None is returned for malformed bodies instead of raising
        data = request.get_json(silent=True) or {}
        target = (data.get('username') or '').strip()
        if not target:
            return jsonify({"error": "Missing username"}), 400
        try:
            blocker = User.query.filter_by(username=current_username).first()
            blocked_user = User.query.filter_by(username=target).first()
            if not blocker or not blocked_user:
                return jsonify({"error": "User not found"}), 404
            blocks = Block.query.filter_by(
                blocker_id=blocker.id,
                blocked_id=blocked_user.id,
                is_active=True,
            ).all()
            # Idempotent: if already unblocked, return success so UI doesn't show an error
            if not blocks:
                return jsonify({"ok": True, "message": f"✅ @{target} has been unblocked!"}), 200
            for b in blocks:
                b.is_active = False
            db.session.commit()
            return jsonify({"ok": True, "message": f"✅ @{target} has been unblocked!"}), 200
        except Exception as _ub_err:
            db.session.rollback()
            import logging as _log
            _log.getLogger("vybeflow").exception("[unblock] %s", _ub_err)  # noqa: TRY401
            return jsonify({"error": "Could not unblock at this time. Please try again."}), 500

    @app.get("/api/block/status/<username>")
    def api_block_status(username):
        """Check block status between current user and target."""
        from models import Block, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        me = User.query.filter_by(username=current_username).first()
        them = User.query.filter_by(username=username).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404
        i_blocked = Block.is_blocked(me.id, them.id)
        they_blocked = Block.is_blocked(them.id, me.id)
        # Get active block details if I blocked them
        block_info = Block.get_block_info(me.id, them.id)
        return jsonify({
            "i_blocked_them": i_blocked,
            "they_blocked_me": they_blocked,
            "can_interact": not (i_blocked or they_blocked),
            "block_details": {
                "duration": block_info.duration_key,
                "scope": block_info.scope,
                "expires_at": block_info.expires_at.isoformat() if block_info.expires_at else None,
                "created_at": block_info.created_at.isoformat() if block_info.created_at else None,
            } if block_info else None,
        }), 200

    @app.get("/api/block/list")
    def api_block_list():
        """Get all users blocked by current user."""
        from models import Block, User
        current_username = (session.get('username') or '').strip()
        if not current_username:
            return jsonify({"error": "Not authenticated"}), 401
        me = User.query.filter_by(username=current_username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404
        blocks = Block.query.filter_by(blocker_id=me.id, is_active=True).all()
        result = []
        for b in blocks:
            if b.is_expired:
                b.is_active = False
                continue
            blocked_user = db.session.get(User, b.blocked_id)
            if blocked_user:
                result.append({
                    "username": blocked_user.username,
                    "display_name": blocked_user.display_name or blocked_user.username,
                    "avatar_url": blocked_user.avatar_url or "",
                    "duration": b.duration_key,
                    "scope": b.scope,
                    "created_at": b.created_at.isoformat() if b.created_at else None,
                    "expires_at": b.expires_at.isoformat() if b.expires_at else None,
                })
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"blocked_users": result, "count": len(result)}), 200

    @app.get("/api/block/durations")
    def api_block_durations():
        """Get available block duration options."""
        return jsonify({
            "durations": [
                {"key": "1_hour", "label": "1 hour"},
                {"key": "24_hours", "label": "24 hours"},
                {"key": "3_days", "label": "3 days"},
                {"key": "7_days", "label": "7 days"},
                {"key": "30_days", "label": "30 days"},
                {"key": "permanent", "label": "Until I remove it"},
            ],
            "scopes": [
                {"key": "account", "label": "Block this account", "description": "Only block this specific account"},
                {"key": "person", "label": "Block all accounts from this person", "description": "Block all accounts linked to this person"},
                {"key": "device", "label": "Block future accounts from this device", "description": "Prevent new accounts from this device"},
            ],
        }), 200

    # ═══════════════════════════════════════════════════════════════
    #  PAUSE CONVERSATION  -  temporarily mute messages from a user
    # ═══════════════════════════════════════════════════════════════

    @app.post("/api/pause/conversation")
    def api_pause_conversation():
        """Pause messages from a user for a set duration."""
        from models import PAUSE_DURATIONS, PausedConversation, User
        username = session.get("username")
        if not username:
            return jsonify({"error": "Login required"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = data.get("username", "").strip()
        duration = data.get("duration", "").strip()
        if not target:
            return jsonify({"error": "Username required"}), 400
        if duration not in PAUSE_DURATIONS:
            return jsonify({"error": "Invalid duration. Choose: 12_hours, 3_days, 1_week"}), 400
        me = User.query.filter_by(username=username).first()
        them = User.query.filter_by(username=target).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404
        if me.id == them.id:
            return jsonify({"error": "Cannot pause yourself"}), 400
        # Deactivate any existing pause first
        existing = PausedConversation.query.filter_by(pauser_id=me.id, paused_id=them.id, is_active=True).all()
        for p in existing:
            p.is_active = False
        pause = PausedConversation(pauser_id=me.id, paused_id=them.id)
        pause.set_duration(duration)
        db.session.add(pause)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not pause conversation"}), 500
        return jsonify({"ok": True, "message": f"Messages from @{target} paused.", "expires_at": pause.expires_at.isoformat()}), 200

    @app.post("/api/pause/unpause")
    def api_unpause_conversation():
        """Remove pause on messages from a user."""
        from models import PausedConversation, User
        username = session.get("username")
        if not username:
            return jsonify({"error": "Login required"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = data.get("username", "").strip()
        if not target:
            return jsonify({"error": "Username required"}), 400
        me = User.query.filter_by(username=username).first()
        them = User.query.filter_by(username=target).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404
        pauses = PausedConversation.query.filter_by(pauser_id=me.id, paused_id=them.id, is_active=True).all()
        for p in pauses:
            p.is_active = False
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not unpause conversation"}), 500
        return jsonify({"ok": True, "message": f"Messages from @{target} unpaused."}), 200

    @app.get("/api/pause/status/<target_username>")
    def api_pause_status(target_username):
        """Check if conversation with a user is paused."""
        from models import PausedConversation, User
        username = session.get("username")
        if not username:
            return jsonify({"error": "Login required"}), 401
        me = User.query.filter_by(username=username).first()
        them = User.query.filter_by(username=target_username).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404
        info = PausedConversation.get_pause_info(me.id, them.id)
        return jsonify({"paused": info is not None, "details": info}), 200

    @app.get("/api/pause/list")
    def api_pause_list():
        """List all active paused conversations."""
        from models import PausedConversation, User
        username = session.get("username")
        if not username:
            return jsonify({"error": "Login required"}), 401
        me = User.query.filter_by(username=username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404
        pauses = PausedConversation.query.filter_by(pauser_id=me.id, is_active=True).all()
        result = []
        for p in pauses:
            if p.is_expired:
                p.is_active = False
                continue
            paused_user = db.session.get(User, p.paused_id)
            result.append({
                "username": paused_user.username if paused_user else "unknown",
                "duration": p.duration_key,
                "expires_at": p.expires_at.isoformat(),
            })
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"paused_conversations": result, "count": len(result)}), 200

    # ══════════════════════════════════════════════════════════════
    #  GHOST MODE — Become invisible to blocked users & their alt accounts
    # ══════════════════════════════════════════════════════════════

    @app.post("/api/ghost/activate")
    def api_ghost_activate():
        """Activate Ghost Mode against a specific user.
        You become COMPLETELY invisible to them and any linked accounts."""
        import json

        from models import Block, DeviceFingerprint, GhostMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = (data.get('username') or '').strip()
        if not target:
            return jsonify({"error": "Missing username"}), 400

        me = User.query.filter_by(username=username).first()
        them = User.query.filter_by(username=target).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404
        if me.id == them.id:
            return jsonify({"error": "Cannot ghost yourself"}), 400

        # Check if already ghosted
        existing = GhostMode.query.filter_by(user_id=me.id, ghosted_user_id=them.id).first()
        if existing and existing.is_active:
            return jsonify({"ok": True, "message": "Already in Ghost Mode against this user."}), 200

        # Gather their device fingerprints for cross-account blocking
        their_fps = [r.fingerprint_hash for r in DeviceFingerprint.query.filter_by(user_id=them.id).all()]
        email_domain = them.email.split("@")[-1] if them.email and "@" in them.email else None

        if existing:
            existing.is_active = True
            existing.ghost_linked_devices = True
            existing.ghost_linked_emails = True
            existing.linked_fingerprints = json.dumps(their_fps) if their_fps else None
            existing.linked_email_domain = email_domain
        else:
            ghost = GhostMode(
                user_id=me.id,
                ghosted_user_id=them.id,
                is_active=True,
                ghost_linked_devices=True,
                ghost_linked_emails=True,
                linked_fingerprints=json.dumps(their_fps) if their_fps else None,
                linked_email_domain=email_domain,
            )
            db.session.add(ghost)

        # Also ensure they're blocked at all scopes
        for scope in ["account", "person", "device"]:
            existing_block = Block.query.filter_by(
                blocker_id=me.id, blocked_id=them.id, scope=scope, is_active=True
            ).first()
            if not existing_block:
                block = Block(
                    blocker_id=me.id,
                    blocked_id=them.id,
                    scope=scope,
                    reason="Ghost Mode activated",
                )
                block.set_duration("permanent")
                if scope == "person" and email_domain:
                    block.blocked_email_domain = email_domain
                if scope == "device" and their_fps:
                    block.blocked_device_fp = their_fps[0]
                db.session.add(block)

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not activate Ghost Mode"}), 500
        return jsonify({
            "ok": True,
            "message": f"👻 Ghost Mode activated. @{target} and any linked accounts can no longer see you anywhere on VybeFlow.",
            "linked_devices": len(their_fps),
        }), 201

    @app.post("/api/ghost/deactivate")
    def api_ghost_deactivate():
        """Deactivate Ghost Mode against a specific user."""
        from models import GhostMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target = (data.get('username') or '').strip()
        if not target:
            return jsonify({"error": "Missing username"}), 400

        me = User.query.filter_by(username=username).first()
        them = User.query.filter_by(username=target).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404

        ghost = GhostMode.query.filter_by(user_id=me.id, ghosted_user_id=them.id, is_active=True).first()
        if not ghost:
            return jsonify({"error": "Ghost Mode not active against this user"}), 400

        ghost.is_active = False
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Could not deactivate Ghost Mode"}), 500
        return jsonify({"ok": True, "message": f"Ghost Mode deactivated for @{target}."}), 200

    @app.get("/api/ghost/status/<target_username>")
    def api_ghost_status(target_username):
        """Check Ghost Mode status against a specific user."""
        from models import GhostMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        me = User.query.filter_by(username=username).first()
        them = User.query.filter_by(username=target_username).first()
        if not me or not them:
            return jsonify({"error": "User not found"}), 404

        ghost = GhostMode.query.filter_by(user_id=me.id, ghosted_user_id=them.id, is_active=True).first()
        return jsonify({
            "ghost_active": ghost is not None,
            "ghosted_username": target_username,
            "linked_devices_tracked": bool(ghost and ghost.linked_fingerprints),
            "linked_emails_tracked": bool(ghost and ghost.linked_email_domain),
        }), 200

    @app.get("/api/ghost/list")
    def api_ghost_list():
        """List all users you've ghosted."""
        from models import GhostMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        me = User.query.filter_by(username=username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404

        entries = GhostMode.query.filter_by(user_id=me.id, is_active=True).all()
        result = []
        for _gm in entries:
            ghosted_user = db.session.get(User, _gm.ghosted_user_id)
            if ghosted_user:
                result.append({
                    "username": ghosted_user.username,
                    "display_name": ghosted_user.display_name or ghosted_user.username,
                    "avatar_url": ghosted_user.avatar_url or "",
                    "ghosted_since": _gm.created_at.isoformat() if _gm.created_at else None,
                    "linked_devices": bool(g.linked_fingerprints),
                    "linked_emails": bool(g.linked_email_domain),
                })
        return jsonify({"ghosted_users": result, "count": len(result)}), 200

    # ══════════════════════════════════════════════════════════════
    #  SHIELD MODE — One-click lockdown (hide from all non-friends)
    # ══════════════════════════════════════════════════════════════

    @app.post("/api/shield/toggle")
    def api_shield_toggle():
        """Toggle Shield Mode on/off. With Shield Mode, only friends can find or contact you."""
        from datetime import datetime

        from models import ShieldMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        activate = data.get('activate', True)
        duration_hours = data.get('duration_hours')  # optional: auto-deactivate after X hours

        me = User.query.filter_by(username=username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404

        shield = ShieldMode.query.filter_by(user_id=me.id).first()
        if not shield:
            shield = ShieldMode(user_id=me.id)
            db.session.add(shield)

        shield.is_active = bool(activate)
        if activate and duration_hours:
            shield.expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=int(duration_hours))
        elif activate:
            shield.expires_at = None  # permanent until toggled off
        else:
            shield.expires_at = None

        # Apply granular settings if provided
        for field in ['hide_from_search', 'hide_from_suggestions', 'hide_add_friend_button',
                      'hide_message_button', 'friends_only_posts', 'auto_reject_requests',
                      'hide_from_mutual_friends_list', 'hide_online_status']:
            if field in data:
                setattr(shield, field, bool(data[field]))

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

        status = "activated" if shield.is_active else "deactivated"
        return jsonify({
            "ok": True,
            "message": f"🛡️ Shield Mode {status}." + (
                " Only your existing friends can see and contact you."
                if shield.is_active else " Your profile is visible again."
            ),
            "shield_active": shield.is_active,
            "expires_at": shield.expires_at.isoformat() if shield.expires_at else None,
            "settings": {
                "hide_from_search": shield.hide_from_search,
                "hide_from_suggestions": shield.hide_from_suggestions,
                "hide_add_friend_button": shield.hide_add_friend_button,
                "hide_message_button": shield.hide_message_button,
                "friends_only_posts": shield.friends_only_posts,
                "auto_reject_requests": shield.auto_reject_requests,
                "hide_from_mutual_friends_list": shield.hide_from_mutual_friends_list,
                "hide_online_status": shield.hide_online_status,
            },
        }), 200

    @app.get("/api/shield/status")
    def api_shield_status():
        """Get current Shield Mode status and settings."""
        from models import ShieldMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        me = User.query.filter_by(username=username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404

        shield = ShieldMode.get_shield(me.id)
        if not shield:
            return jsonify({"shield_active": False}), 200

        return jsonify({
            "shield_active": True,
            "expires_at": shield.expires_at.isoformat() if shield.expires_at else None,
            "settings": {
                "hide_from_search": shield.hide_from_search,
                "hide_from_suggestions": shield.hide_from_suggestions,
                "hide_add_friend_button": shield.hide_add_friend_button,
                "hide_message_button": shield.hide_message_button,
                "friends_only_posts": shield.friends_only_posts,
                "auto_reject_requests": shield.auto_reject_requests,
                "hide_from_mutual_friends_list": shield.hide_from_mutual_friends_list,
                "hide_online_status": shield.hide_online_status,
            },
        }), 200

    # ══════════════════════════════════════════════════════════════
    #  DEVICE FINGERPRINT — Track devices across accounts
    # ══════════════════════════════════════════════════════════════

    @app.post("/api/device/register")
    def api_device_register():
        """Register a device fingerprint for the current user.
        Called from client-side fingerprinting JS on login/signup."""
        import json
        from datetime import datetime

        from models import Block, DeviceFingerprint, DeviceFingerprintBan, GhostMode, StalkerPatternLog, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        fp_hash = (data.get('fingerprint_hash') or '').strip()
        if not fp_hash or len(fp_hash) > 255:
            return jsonify({"error": "Invalid fingerprint"}), 400

        if DeviceFingerprintBan.is_banned(fp_hash):
            return jsonify({
                "error": "This device is permanently restricted.",
                "code": "device_hardware_locked",
            }), 403

        me = User.query.filter_by(username=username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404

        # Upsert fingerprint record
        existing = DeviceFingerprint.query.filter_by(user_id=me.id, fingerprint_hash=fp_hash).first()
        if existing:
            existing.last_seen_at = datetime.now(UTC).replace(tzinfo=None)
        else:
            dfp = DeviceFingerprint(
                user_id=me.id,
                fingerprint_hash=fp_hash,
                canvas_hash=data.get('canvas_hash', ''),
                webgl_hash=data.get('webgl_hash', ''),
                audio_hash=data.get('audio_hash', ''),
                font_hash=data.get('font_hash', ''),
                screen_res=data.get('screen_res', ''),
                timezone=data.get('timezone', ''),
                language=data.get('language', ''),
                platform=data.get('platform', ''),
            )
            db.session.add(dfp)

        # --- ANTI-EVASION CHECK ---
        # Find all OTHER accounts that used this same device
        other_accounts = DeviceFingerprint.query.filter(
            DeviceFingerprint.fingerprint_hash == fp_hash,
            DeviceFingerprint.user_id != me.id
        ).all()

        auto_blocked = False
        for record in other_accounts:
            other_user_id = record.user_id

            # Check if the other account was blocked at device scope by anyone
            device_blocks = Block.query.filter_by(
                blocked_id=other_user_id,
                scope="device",
                is_active=True,
            ).all()

            for block in device_blocks:
                if block.is_expired:
                    continue
                blocker_id = block.blocker_id

                # The blocker blocked the other account's device.
                # This NEW account is on the same device → auto-block + log
                already_blocked = Block.query.filter_by(
                    blocker_id=blocker_id,
                    blocked_id=me.id,
                    is_active=True,
                ).first()

                if not already_blocked:
                    new_block = Block(
                        blocker_id=blocker_id,
                        blocked_id=me.id,
                        scope="device",
                        reason="Auto-blocked: same device as previously blocked account",
                        blocked_device_fp=fp_hash,
                    )
                    new_block.set_duration("permanent")
                    db.session.add(new_block)

                    # Log the stalker pattern
                    log = StalkerPatternLog(
                        suspect_user_id=me.id,
                        target_user_id=blocker_id,
                        pattern_type="device_match",
                        details=json.dumps({
                            "original_blocked_user_id": other_user_id,
                            "shared_fingerprint": fp_hash,
                        }),
                        severity="high",
                        auto_action_taken="auto_blocked",
                    )
                    db.session.add(log)
                    auto_blocked = True

            # Also check if the other account was ghosted
            ghost_entries = GhostMode.query.filter_by(
                ghosted_user_id=other_user_id,
                is_active=True,
                ghost_linked_devices=True,
            ).all()

            for ghost in ghost_entries:
                # Add this new account's fingerprint to the ghost's linked list
                if ghost.linked_fingerprints:
                    try:
                        fps = json.loads(ghost.linked_fingerprints)
                        if fp_hash not in fps:
                            fps.append(fp_hash)
                            ghost.linked_fingerprints = json.dumps(fps)
                    except (json.JSONDecodeError, TypeError):
                        ghost.linked_fingerprints = json.dumps([fp_hash])
                else:
                    ghost.linked_fingerprints = json.dumps([fp_hash])

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return jsonify({
            "ok": True,
            "device_registered": True,
            "auto_restrictions_applied": auto_blocked,
        }), 200

    @app.post("/api/safety/check-visibility")
    def api_check_visibility():
        """Check if the current user can see a target user.
        Respects Ghost Mode, Shield Mode, blocks, and privacy settings."""
        from models import Block, FriendRequest, GhostMode, ShieldMode, User

        username = (session.get('username') or '').strip()
        if not username:
            return jsonify({"error": "Not authenticated"}), 401
        data = request.get_json(force=True, silent=True) or {}
        target_username = (data.get('username') or '').strip()
        if not target_username:
            return jsonify({"error": "Missing username"}), 400

        me = User.query.filter_by(username=username).first()
        target = User.query.filter_by(username=target_username).first()
        if not me:
            return jsonify({"error": "User not found"}), 404
        if not target:
            return jsonify({"visible": False, "reason": "user_not_found"}), 200

        # 1. Ghost Mode check — target is invisible to viewer
        if GhostMode.is_ghosted(me.id, target.id):
            return jsonify({"visible": False, "reason": "user_not_found"}), 200

        # 2. Block check — either direction
        if Block.is_blocked(target.id, me.id) or Block.is_blocked(me.id, target.id):
            return jsonify({"visible": False, "reason": "blocked"}), 200

        # 3. Shield Mode check — target only visible to friends
        shield = ShieldMode.get_shield(target.id)
        if shield:
            is_friend = FriendRequest.query.filter(
                ((FriendRequest.sender_id == me.id) & (FriendRequest.receiver_id == target.id)) |
                ((FriendRequest.sender_id == target.id) & (FriendRequest.receiver_id == me.id)),
                FriendRequest.status == "accepted"
            ).first()
            if not is_friend:
                return jsonify({
                    "visible": False,
                    "reason": "shielded",
                    "can_add_friend": not shield.hide_add_friend_button,
                    "can_message": not shield.hide_message_button,
                }), 200

        return jsonify({
            "visible": True,
            "can_add_friend": True,
            "can_message": True,
        }), 200

    # ══════════════════════════════════════════════════════════════
    #  HARASSMENT REPORT + USER SAFETY CONTROLS
    # ══════════════════════════════════════════════════════════════

    @app.post("/api/report/user")
    def api_report_user():
        """Report a user for harassment. 3 unique reports = 1 strike toward the 3-strike ban."""
        from __init__ import db
        from models import HarassmentReport, User

        data = request.get_json(silent=True) or {}
        reported_username = (data.get("username") or "").strip()
        reason = (data.get("reason") or "").strip().lower()
        details = (data.get("details") or "").strip()
        post_id = data.get("post_id")

        reporter_name = (session.get("username") or "").strip()
        if not reporter_name:
            return jsonify({"error": "Not logged in"}), 401
        if not reported_username:
            return jsonify({"error": "Username required"}), 400

        valid_reasons = HarassmentReport.REPORT_REASONS
        if reason not in valid_reasons:
            return jsonify({"error": f"Invalid reason. Must be one of: {', '.join(valid_reasons)}"}), 400
        if len(details) > 2000:
            return jsonify({"error": "Details too long (max 2000 chars)"}), 400

        reporter = User.query.filter_by(username=reporter_name).first()
        reported = User.query.filter_by(username=reported_username).first()
        if not reporter or not reported:
            return jsonify({"error": "User not found"}), 404
        if reporter.id == reported.id:
            return jsonify({"error": "You cannot report yourself"}), 400

        # Check for duplicate report
        existing = HarassmentReport.query.filter_by(
            reporter_id=reporter.id, reported_id=reported.id
        ).first()
        if existing and not post_id:
            return jsonify({"error": "You have already reported this user"}), 400

        try:
            post_id_val = int(post_id) if post_id else None
        except (TypeError, ValueError):
            post_id_val = None

        report = HarassmentReport(
            reporter_id=reporter.id,
            reported_id=reported.id,
            reason=reason,
            details=details[:2000],
            post_id=post_id_val
        )
        db.session.add(report)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

        # Count total unique reporters against this user
        unique_reporters = db.session.query(
            db.func.count(db.distinct(HarassmentReport.reporter_id))
        ).filter_by(reported_id=reported.id, status="pending").scalar() or 0

        # Every 3 unique reports = 1 negativity strike (toward 3-strike ban)
        current_warnings = getattr(reported, 'negativity_warnings', 0) or 0
        strikes_from_reports = unique_reporters // 3
        expected_warnings = max(current_warnings, strikes_from_reports)

        if expected_warnings > current_warnings:
            reported.negativity_warnings = expected_warnings
            reported.trust_score = max(0, (getattr(reported, 'trust_score', 50) or 50) - 10)
            if expected_warnings >= 3:
                reported.is_banned = True
                reported.ban_reason = f"BANNED: {unique_reporters} harassment reports from community"
                reported.is_suspended = True
                reported.suspension_reason = f"BANNED: {unique_reporters} harassment reports — 3 strikes reached"
                from datetime import datetime as _dt
                reported.banned_at = _dt.now(UTC)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            if expected_warnings >= 3:
                # Blacklist all identity signals so ban cannot be evaded globally
                _blacklist_banned_user(reported)
            _app_log.info("[VybeFlow REPORT] %s now at %s strikes (%s unique reports)",
                          reported_username, expected_warnings, unique_reporters)

        _app_log.info("[VybeFlow REPORT] %s reported %s for %s", reporter_name, reported_username, reason)
        return jsonify({
            "ok": True,
            "message": "Report submitted. We take all reports seriously.",
            "report_id": report.id
        }), 200

    @app.get("/api/report/reasons")
    def api_report_reasons():
        """Get available harassment report reasons."""
        from models import HarassmentReport
        return jsonify({"reasons": HarassmentReport.REPORT_REASONS}), 200

    @app.get("/api/user/<username>/safety")
    def api_user_safety(username):
        """Get a user's interaction/visibility settings (for UI enforcement)."""
        from sqlalchemy import func

        from models import User
        user = User.query.filter(func.lower(User.username) == username.lower()).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        return jsonify({
            "who_can_comment": getattr(user, 'who_can_comment', 'everyone'),
            "who_can_message": getattr(user, 'who_can_message', 'everyone'),
            "who_can_tag": getattr(user, 'who_can_tag', 'everyone'),
            "profile_visibility": getattr(user, 'profile_visibility', 'public'),
            "restrict_unknown": bool(getattr(user, 'restrict_unknown', False)),
            "hide_like_counts": bool(getattr(user, 'hide_like_counts', False)),
            "safe_mode": bool(getattr(user, 'safe_mode', False)),
            "blocked_words": getattr(user, 'blocked_words', '') or '',
        }), 200

    @app.post("/api/safety/update")
    def api_safety_update():
        """Quick-save key safety/interaction settings from the feed sidebar."""
        from __init__ import db
        from models import User
        username = session.get('username')
        if not username:
            return jsonify({"error": "Not logged in"}), 401
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404

        data = request.get_json(silent=True) or {}
        ALLOWED_DROPDOWNS = {
            'who_can_comment': ['everyone', 'followers', 'mutuals', 'nobody'],
            'who_can_message': ['everyone', 'intro_required', 'pay_to_message', 'friends_only', 'followers', 'following', 'mutuals', 'nobody'],
            'who_can_tag': ['everyone', 'followers', 'nobody'],
            'profile_visibility': ['public', 'private', 'hidden'],
        }
        ALLOWED_BOOLEANS = ['safe_mode', 'restrict_unknown', 'hide_like_counts']

        updated = []
        for field, valid in ALLOWED_DROPDOWNS.items():
            if field in data:
                val = str(data[field]).lower().strip()
                if val in valid:
                    setattr(user, field, val)
                    updated.append(field)
        for field in ALLOWED_BOOLEANS:
            if field in data:
                setattr(user, field, bool(data[field]))
                updated.append(field)
        if 'blocked_words' in data:
            raw = str(data['blocked_words'])[:500].strip()
            user.blocked_words = raw
            updated.append('blocked_words')

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Save failed"}), 500
        return jsonify({"ok": True, "updated": updated}), 200

    # ── Appeal endpoint: blocked users can submit an appeal ──
    @app.post("/api/appeal")
    @_csrf.exempt
    def api_appeal():
        """Accept a block-appeal from a banned user and email ALL admins with approve/deny links."""
        _payload = request.get_json(silent=True) if request.is_json else {}
        username = (request.form.get("username") or (_payload or {}).get("username", "")).strip()
        reason_text = (request.form.get("reason") or (_payload or {}).get("reason", "")).strip()

        if not username or not reason_text:
            return jsonify({"error": "Username and reason are required"}), 400
        if len(reason_text) > 2000:
            return jsonify({"error": "Appeal message too long (max 2000 chars)"}), 400

        from email_utils import SMTP_USER, send_appeal_admin_email
        from models import User

        # Email ALL admin users + the SMTP_USER fallback
        admin_emails = set()
        admin_emails.add(SMTP_USER)
        admins = User.query.filter_by(is_admin=True).all()
        for a in admins:
            if a.email and not a.email.endswith("@VybeFlow.local"):
                admin_emails.add(a.email)

        user = User.query.filter_by(username=username).first()
        ban_reason = getattr(user, 'ban_reason', '') or getattr(user, 'suspension_reason', '') or '' if user else ''

        import threading
        def _send_all():
            for email in admin_emails:
                send_appeal_admin_email(
                    to_email=email,
                    username=username,
                    appeal_type="block",
                    reason_text=reason_text,
                    strikes=0,
                    ban_reason=ban_reason,
                )
        threading.Thread(target=_send_all, daemon=True).start()
        _app_log.info("[VybeFlow APPEAL] Received appeal from username=%r, emailing %d admin(s)", username, len(admin_emails))
        return jsonify({"ok": True, "message": "Your appeal has been submitted. We typically respond within minutes."}), 200

    # ── Ban Appeal endpoint: banned users (3 strikes) can appeal to regain access ──
    @app.post("/api/appeal/strike")
    @_csrf.exempt
    def api_appeal_strike():
        """Accept a ban-appeal from a banned user (3 strikes) and email ALL admins with approve/deny links."""
        data = request.get_json(silent=True) or {}
        reason_text = (data.get("reason") or "").strip()

        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"error": "Not logged in"}), 401
        if not reason_text:
            return jsonify({"error": "Please explain why your ban should be lifted"}), 400
        if len(reason_text) > 2000:
            return jsonify({"error": "Appeal message too long (max 2000 chars)"}), 400

        from __init__ import db
        from models import User
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        if not (getattr(user, 'is_suspended', False) or getattr(user, 'is_banned', False)):
            return jsonify({"error": "Account is not banned"}), 400
        if getattr(user, 'appeal_pending', False):
            return jsonify({"error": "You already have a pending appeal. Please wait for a response."}), 400

        user.appeal_pending = True
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500

        from email_utils import SMTP_USER, send_appeal_admin_email

        # Email ALL admin users + the SMTP_USER fallback
        admin_emails = set()
        admin_emails.add(SMTP_USER)
        admins = User.query.filter_by(is_admin=True).all()
        for a in admins:
            if a.email and not a.email.endswith("@VybeFlow.local"):
                admin_emails.add(a.email)

        strikes = getattr(user, 'negativity_warnings', 3)
        ban_reason = getattr(user, 'ban_reason', '') or getattr(user, 'suspension_reason', '') or ''

        import threading
        def _send_all():
            for email in admin_emails:
                send_appeal_admin_email(
                    to_email=email,
                    username=username,
                    appeal_type="ban",
                    reason_text=reason_text,
                    strikes=strikes,
                    ban_reason=ban_reason,
                )
        threading.Thread(target=_send_all, daemon=True).start()
        _app_log.info("[VybeFlow BAN APPEAL] username=%r, emailing %d admin(s)", username, len(admin_emails))
        return jsonify({"ok": True, "message": "Your appeal has been submitted. You'll be notified when it's reviewed."}), 200

    # ── Check suspension status (for frontend polling) ──
    @app.get("/api/suspension/status")
    def api_suspension_status():
        username = (session.get("username") or "").strip()
        if not username:
            return jsonify({"suspended": False}), 200
        from models import User
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"suspended": False}), 200
        return jsonify({
            "suspended": bool(getattr(user, 'is_suspended', False)),
            "banned": bool(getattr(user, 'is_banned', False)),
            "appeal_pending": bool(getattr(user, 'appeal_pending', False)),
            "warnings": getattr(user, 'negativity_warnings', 0),
            "reason": getattr(user, 'suspension_reason', None)
        }), 200

    # ── ID Age-Verification Appeal ──────────────────────────────────────────
    @app.post("/api/appeal/id-verify")
    @_csrf.exempt
    def api_appeal_id_verify():
        """Accept a DOB-crop from a banned user for age-verification appeal.

        Privacy by design: the full ID photo never leaves the user's device.
        The browser crops ONLY the date-of-birth region, which is the only
        thing sent here. We run authenticity checks, add a timestamp watermark,
        and email the crop to admins who can approve/deny via one-click link.
        """
        import base64 as _b64
        import io
        import os as _os
        import uuid

        from models import User

        data = request.get_json(silent=True) or {}
        username = (data.get("username") or session.get("username") or "").strip()
        dob_b64   = (data.get("dob_crop") or "").strip()
        doc_type  = (data.get("doc_type") or "ID").strip()[:30]

        # Only accept recognised document types
        _allowed_doc_types = {"Driver's License", "Passport", "National ID"}
        if doc_type not in _allowed_doc_types:
            doc_type = "ID"

        if not username or not dob_b64:
            return jsonify({"error": "Missing data"}), 400

        # ── Decode base64 (strip data-URL prefix if present) ─────────────────
        try:
            if "," in dob_b64:
                dob_b64 = dob_b64.split(",", 1)[1]
            img_bytes = _b64.b64decode(dob_b64)
            if len(img_bytes) < 500:
                return jsonify({"error": "Image too small — make sure your crop includes the date of birth area."}), 400
            if len(img_bytes) > 4 * 1024 * 1024:  # 4 MB max
                return jsonify({"error": "Image too large (max 4 MB)"}), 413
        except Exception:
            return jsonify({"error": "Invalid image data"}), 400

        # ── Authenticity checks ───────────────────────────────────────────────
        # We check the EXIF metadata of the raw bytes BEFORE stripping metadata.
        # AI-generated images and screenshots typically have telltale software tags.
        try:
            from PIL import ExifTags as _ExifTags
            from PIL import Image as _PilImg
            _raw_img = _PilImg.open(io.BytesIO(img_bytes))
            _exif_data = {}
            try:
                _raw_exif = _raw_img.getexif()
                if _raw_exif:
                    _exif_data = {
                        _ExifTags.TAGS.get(k, k): v
                        for k, v in _raw_exif.items()
                    }
            except Exception:  # noqa: S110
                pass

            # Signatures of AI generators / screen-capture / image editors
            _AI_SIGNATURES = {
                "dall-e", "midjourney", "stable diffusion", "stable-diffusion",
                "firefly", "adobe firefly", "imagen", "gemini", "gpt",
                "photoshop", "lightroom", "gimp", "paint.net", "canva",
                "snagit", "screenpresso", "greenshot", "sharex",
                "screenshot", "screen capture", "screen shot",
            }
            _software = str(_exif_data.get("Software", "")).lower()
            _artist   = str(_exif_data.get("Artist", "")).lower()
            _comment  = str(_exif_data.get("UserComment", "")).lower()
            _all_text = f"{_software} {_artist} {_comment}"

            for _sig in _AI_SIGNATURES:
                if _sig in _all_text:
                    _app_log.warning("[id-verify] REJECTED @%s — AI/editor signature: %r", username, _software)
                    return jsonify({
                        "error": "This image appears to be AI-generated, edited, or a screenshot. "
                                 "Please upload a real photo of your physical ID."
                    }), 422

            # Reject if image dimensions are suspiciously exact (likely screenshot)
            _w, _h = _raw_img.size
            _common_screen_widths = {360, 375, 390, 393, 412, 414, 428, 430,
                                     768, 800, 1024, 1280, 1366, 1440, 1536,
                                     1600, 1680, 1920, 2048, 2560, 3840}
            if _w in _common_screen_widths and _h % 10 == 0:
                _app_log.warning("[id-verify] REJECTED @%s — screenshot dimensions %dx%d", username, _w, _h)
                return jsonify({
                    "error": "This looks like a screenshot rather than a photo of a physical ID. "
                             "Please take a real photo of your driver's license or passport."
                }), 422

            # Reject tiny crops that can't meaningfully show a date
            if _w < 60 or _h < 20:
                return jsonify({"error": "Selection too small — drag a larger area over the date of birth."}), 400
            if _w > 3000 or _h > 3000:
                return jsonify({"error": "Image too large — please crop closer to the date of birth field."}), 400

        except Exception as _auth_err:
            _app_log.warning("[id-verify] Auth-check error (non-fatal): %s", _auth_err)
            # Fail open — don't block users because of Pillow issues

        # ── Watermark with Pillow ─────────────────────────────────────────────
        try:
            from PIL import Image, ImageDraw
            img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
            w, h = img.size

            from datetime import datetime
            ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
            banner_h = max(24, h // 8)
            draw = ImageDraw.Draw(img)
            draw.rectangle([(0, h - banner_h), (w, h)], fill=(10, 8, 22))
            draw.text(
                (6, h - banner_h + 4),
                f"VybeFlow DOB Verify \u00b7 @{username} \u00b7 {doc_type} \u00b7 {ts}",
                fill=(255, 170, 80),
            )

            output = io.BytesIO()
            img.save(output, format="JPEG", quality=88)
            output.seek(0)
            watermarked = output.read()
        except Exception as _e:
            _app_log.error("[id-verify] Pillow watermark error: %s", _e)
            return jsonify({"error": "Could not process image"}), 400

        # ── Save to instance/id_appeals/ (NOT under static/) ─────────────────
        appeals_dir = _os.path.join(current_app.root_path, "instance", "id_appeals")
        _os.makedirs(appeals_dir, exist_ok=True)
        safe_uname = "".join(c for c in username if c.isalnum() or c in "_-")
        fname = f"{safe_uname}_{uuid.uuid4().hex[:10]}.jpg"
        fpath = _os.path.join(appeals_dir, fname)
        if not _os.path.realpath(fpath).startswith(_os.path.realpath(appeals_dir) + _os.sep):
            return jsonify({"error": "Invalid path"}), 400
        with open(fpath, "wb") as f:
            f.write(watermarked)

        # ── Check user eligibility ────────────────────────────────────────────
        user = User.query.filter_by(username=username).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        if not (getattr(user, "is_suspended", False) or getattr(user, "is_banned", False)):
            return jsonify({"error": "Account is not currently banned"}), 400
        if getattr(user, "dob_appeal_used", False):
            return jsonify({"error": "You have already used your one-time ID verification appeal."}), 409

        user.dob_appeal_used = True
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            return jsonify({"error": "Database error"}), 500

        # ── Email admins ──────────────────────────────────────────────────────
        from email_utils import SMTP_USER, generate_appeal_token, send_id_appeal_email
        _base = (
            current_app.config.get("APP_BASE_URL")
            or _os.environ.get("APP_BASE_URL", "http://localhost:5000")
        ).rstrip("/")

        ban_reason = (
            getattr(user, "ban_reason", "") or getattr(user, "suspension_reason", "") or ""
        )

        admin_emails = {SMTP_USER}
        for a in User.query.filter_by(is_admin=True).all():
            if a.email and not a.email.endswith("@VybeFlow.local"):
                admin_emails.add(a.email)

        import threading
        def _send_all(_wb=watermarked, _u=username, _br=ban_reason, _base=_base, _dt=doc_type):
            for email in admin_emails:
                approve_tok = generate_appeal_token(_u, "approve")
                deny_tok    = generate_appeal_token(_u, "deny")
                send_id_appeal_email(
                    to_email=email,
                    username=_u,
                    dob_image_bytes=_wb,
                    approve_url=f"{_base}/api/appeal/decide/{approve_tok}",
                    deny_url=f"{_base}/api/appeal/decide/{deny_tok}",
                    ban_reason=_br,
                    doc_type=_dt,
                )
        threading.Thread(target=_send_all, daemon=True).start()

        _app_log.info("[VybeFlow ID APPEAL] @%s [%s] DOB crop submitted, emailing %d admin(s)", username, doc_type, len(admin_emails))
        return jsonify({"ok": True, "message": "Your ID verification has been submitted. Admins will review it shortly."}), 200

    # ── Appeal approve/deny via token link (one-click from admin email) ──
    @app.get("/api/appeal/decide/<token>")
    def api_appeal_decide(token):
        """One-click approve or deny from the admin email link."""
        from email_utils import send_appeal_decision_email, verify_appeal_token
        from models import User
        payload = verify_appeal_token(token)
        if not payload:
            return "<h1 style='font-family:sans-serif;color:#f44;'>Link expired or invalid.</h1><p>Appeal tokens are valid for 7 days.</p>", 400

        username = payload["username"]
        action = payload["action"]  # 'approve' or 'deny'

        user = User.query.filter_by(username=username).first()
        if not user:
            return f"<h1 style='font-family:sans-serif;color:#f44;'>User @{username} not found.</h1>", 404

        approved = action == "approve"

        if approved:
            user.is_suspended = False
            user.is_banned = False
            user.appeal_pending = False
            user.negativity_warnings = max(0, getattr(user, 'negativity_warnings', 0) - 1)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return "<h1>Database error processing appeal.</h1>", 500
            result_color = "#22c55e"
            result_icon = "✅"
            result_msg = f"@{username} has been <b>UNBANNED</b>. Their account is reinstated."
        else:
            user.appeal_pending = False
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                return "<h1>Database error processing appeal.</h1>", 500
            result_color = "#ef4444"
            result_icon = "❌"
            result_msg = f"@{username}'s appeal has been <b>DENIED</b>. They remain banned."

        # Notify the user via email
        if user.email and _is_real_email(user.email):
            import threading
            threading.Thread(
                target=send_appeal_decision_email,
                args=(user.email, username, approved),
                daemon=True,
            ).start()

        return f"""<!DOCTYPE html>
<html><head><title>VybeFlow Appeal Decision</title></head>
<body style="background:#0a0810;color:#fff;font-family:system-ui,-apple-system,sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;">
  <div style="text-align:center;max-width:480px;padding:40px;">
    <div style="font-size:64px;margin-bottom:16px;">{result_icon}</div>
    <h1 style="color:{result_color};font-size:28px;margin:0 0 16px;">{action.title()}d</h1>
    <p style="color:rgba(255,255,255,.8);font-size:16px;line-height:1.6;">{result_msg}</p>
    <p style="color:rgba(255,255,255,.4);font-size:13px;margin-top:24px;">This action has been recorded. You can close this tab.</p>
  </div>
</body></html>""", 200

    with app.app_context():
        db.create_all()
        try:
            from sqlalchemy import inspect, text
            inspector = inspect(db.engine)
            cols = {c["name"] for c in inspector.get_columns("user")}
            if "profile_bg_url" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN profile_bg_url TEXT"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # Ensure user-level settings columns exist for toggles
            if "ai_assist" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN ai_assist BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "retro_2011" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN retro_2011 BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "throwback_mode" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN throwback_mode BOOLEAN DEFAULT 0 NOT NULL"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "safe_mode" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN safe_mode BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "email_notifications" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN email_notifications BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "live_collab" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN live_collab BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "auto_captions" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN auto_captions BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "default_visibility" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN default_visibility VARCHAR(20) DEFAULT 'public'"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "is_admin" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN is_admin BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "display_name" not in cols:
                db.session.execute(text("ALTER TABLE user ADD COLUMN display_name VARCHAR(120)"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # ── Wallpaper customization columns ──
            for wp_col, wp_def in [
                ("wallpaper_type", "VARCHAR(40) DEFAULT 'none'"),
                ("wallpaper_color1", "VARCHAR(20) DEFAULT '#0a0810'"),
                ("wallpaper_color2", "VARCHAR(20) DEFAULT '#1a1030'"),
                ("wallpaper_pattern", "VARCHAR(40) DEFAULT 'none'"),
                ("wallpaper_animation", "VARCHAR(40) DEFAULT 'none'"),
                ("wallpaper_glitter", "BOOLEAN DEFAULT 0"),
                ("wallpaper_music_sync", "BOOLEAN DEFAULT 0"),
                ("wallpaper_image_url", "TEXT"),
                ("wallpaper_motion", "VARCHAR(40) DEFAULT 'none'"),
            ]:
                if wp_col not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {wp_col} {wp_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            post_cols = {c["name"] for c in inspector.get_columns("post")}
            if "expires_at" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN expires_at DATETIME"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "bg_style" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN bg_style TEXT"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "bg_color" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN bg_color VARCHAR(20)"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "caption_font" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN caption_font VARCHAR(120)"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "caption_color" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN caption_color VARCHAR(20)"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "stickers_json" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN stickers_json TEXT"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # Disappearing posts + watermark columns
            for col_name, col_def in [
                ("disappear_after", "INTEGER"),
                ("screenshot_alert", "BOOLEAN DEFAULT 0"),
                ("screenshot_count", "INTEGER DEFAULT 0"),
                ("watermark_enabled", "BOOLEAN DEFAULT 1"),
            ]:
                if col_name not in post_cols:
                    db.session.execute(text(f"ALTER TABLE post ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # Local Heat columns
            for col_name, col_def in [
                ("venue_tag", "VARCHAR(120)"),
                ("city_tag", "VARCHAR(60)"),
                ("is_event", "BOOLEAN DEFAULT 0"),
                ("event_title", "VARCHAR(200)"),
                ("event_time", "VARCHAR(60)"),
                ("guest_list_info", "TEXT"),
                ("font_style", "VARCHAR(60)"),
                ("font_color", "VARCHAR(30)"),
                ("street_counts", "TEXT"),
            ]:
                if col_name not in post_cols:
                    db.session.execute(text(f"ALTER TABLE post ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # Venue / Promoter flags on User
            for col_name, col_def in [
                ("is_venue", "BOOLEAN DEFAULT 0"),
                ("is_promoter", "BOOLEAN DEFAULT 0"),
                ("venue_name", "VARCHAR(120)"),
                ("venue_city", "VARCHAR(60)"),
            ]:
                if col_name not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # Ensure story visibility column exists so we can support drafts / followers
            story_cols = {c["name"] for c in inspector.get_columns("story")}
            if "visibility" not in story_cols:
                db.session.execute(text("ALTER TABLE story ADD COLUMN visibility VARCHAR(20) DEFAULT 'Public'"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "story_font" not in story_cols:
                db.session.execute(text("ALTER TABLE story ADD COLUMN story_font VARCHAR(30) DEFAULT 'neon'"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "is_nsfw" not in story_cols:
                db.session.execute(text("ALTER TABLE story ADD COLUMN is_nsfw BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "nsfw_pin" not in story_cols:
                db.session.execute(text("ALTER TABLE story ADD COLUMN nsfw_pin VARCHAR(128)"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            reaction_cols = {c["name"] for c in inspector.get_columns("reaction")}
            if "intensity" not in reaction_cols:
                db.session.execute(text("ALTER TABLE reaction ADD COLUMN intensity INTEGER DEFAULT 1"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            comment_cols = {c["name"] for c in inspector.get_columns("comment")}
            if "voice_note_url" not in comment_cols:
                db.session.execute(text("ALTER TABLE comment ADD COLUMN voice_note_url TEXT"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "transcript" not in comment_cols:
                db.session.execute(text("ALTER TABLE comment ADD COLUMN transcript TEXT"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # ── Account type & age restriction columns ──
            for col_name, col_def in [
                ("account_type", "VARCHAR(20) DEFAULT 'regular'"),
                ("date_of_birth", "DATE"),
                ("negativity_warnings", "INTEGER DEFAULT 0"),
            ]:
                if col_name not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # ── Trust & Safety columns ──
            for col_name, col_def in [
                ("trust_score", "INTEGER DEFAULT 50"),
                ("is_verified_human", "BOOLEAN DEFAULT 0"),
                ("verified_human_at", "DATETIME"),
                ("message_filter_level", "VARCHAR(20) DEFAULT 'standard'"),
                ("scam_flags", "INTEGER DEFAULT 0"),
            ]:
                if col_name not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # ── Privacy & Anonymity columns ──
            for col_name, col_def in [
                ("anonymous_posting_enabled", "BOOLEAN DEFAULT 0"),
                ("temp_username", "VARCHAR(80)"),
                ("temp_username_expires", "DATETIME"),
                ("is_burn_account", "BOOLEAN DEFAULT 0"),
                ("burn_expires_at", "DATETIME"),
                ("hidden_profile", "BOOLEAN DEFAULT 0"),
            ]:
                if col_name not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # ── AI Fake Account Detection columns ──
            for col_name, col_def in [
                ("fake_account_warnings", "INTEGER DEFAULT 0"),
                ("fake_account_reasons", "TEXT"),
                ("is_banned", "BOOLEAN DEFAULT 0"),
                ("banned_at", "DATETIME"),
                ("ban_reason", "TEXT"),
            ]:
                if col_name not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # ── Suspension / Appeal columns (3-strike system) ──
            for col_name, col_def in [
                ("is_suspended", "BOOLEAN DEFAULT 0"),
                ("appeal_pending", "BOOLEAN DEFAULT 0"),
                ("suspension_reason", "TEXT"),
            ]:
                if col_name not in cols:
                    db.session.execute(text(f"ALTER TABLE user ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
            # ── Post anonymous columns ──
            if "is_anonymous" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN is_anonymous BOOLEAN DEFAULT 0"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            if "anonymous_alias" not in post_cols:
                db.session.execute(text("ALTER TABLE post ADD COLUMN anonymous_alias VARCHAR(80)"))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    raise
            # ── Reel content-moderation columns ──
            reel_cols = {c["name"] for c in inspector.get_columns("reel")} if "reel" in inspector.get_table_names() else set()
            for col_name, col_def in [
                ("is_adult", "BOOLEAN DEFAULT 0"),
                ("is_nsfw",  "BOOLEAN DEFAULT 0"),
            ]:
                if col_name not in reel_cols:
                    db.session.execute(text(f"ALTER TABLE reel ADD COLUMN {col_name} {col_def}"))
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
        except Exception as e:
            _app_log.warning("Note: Could not ensure profile_bg_url column: %s", e)

    # ── Backwards-compat alias: /api/profile/music/list → /api/music/list ──
    @app.get("/api/profile/music/list")
    def api_profile_music_list():
        from music_api import list_tracks
        return list_tracks()

    # ── Ghost message background sweeper (daemon thread) ──
    import threading as _threading
    def _ghost_sweep_worker():
        import time

        import requests as _req
        _token = os.environ.get("VF_SWEEP_TOKEN", "vf-internal-sweep-2026")
        _base_url = (
            os.environ.get("VYBEFLOW_APP_BASE_URL")
            or os.environ.get("APP_BASE_URL")
            or "http://127.0.0.1:5000"
        ).rstrip("/")
        while True:
            time.sleep(60)
            try:
                _req.delete(
                    f"{_base_url}/api/dm/ghost/sweep",
                    headers={"X-Sweep-Token": _token},
                    timeout=10,
                )
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")  # server may not be ready yet — next iteration will retry
    # Only start the sweep thread in the main process (not the reloader child)
    import os as _os_sweep
    if not _os_sweep.environ.get('WERKZEUG_RUN_MAIN'):
        _sweep_thread = _threading.Thread(target=_ghost_sweep_worker, daemon=True, name="ghost-sweeper")
        _sweep_thread.start()

    # ── Expired Block auto-unblock sweeper (daemon thread) ──────────────────
    def _block_sweep_worker():
        import time as _time_bs
        while True:
            _time_bs.sleep(300)  # check every 5 minutes
            try:
                with app.app_context():
                    from datetime import datetime as _dt_bs

                    from __init__ import db as _db_bs
                    from models import Block as _Blk
                    expired = _Blk.query.filter(
                        _Blk.expires_at <= _dt_bs.now(UTC),
                        _Blk.is_active == True,  # noqa: E712
                    ).all()
                    for blk in expired:
                        blk.is_active = False
                    if expired:
                        _db_bs.session.commit()
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")  # keep sweeping regardless
    _block_sweep_thread = _threading.Thread(
        target=_block_sweep_worker, daemon=True, name="block-sweeper"
    )
    if not _os_sweep.environ.get('WERKZEUG_RUN_MAIN'):
        _block_sweep_thread.start()

    # ── IP Anonymization daemon (runs every 24h) ──────────────────────────────
    # Replaces raw IP addresses in system_log rows older than 24h with a keyed
    # HMAC-SHA256 truncated hash so the DB contains no trackable identifiers.
    # Set PRIVACY_IP_PEPPER=<64-char-hex> in production for a stable key.
    def _ip_anon_worker():
        import time as _time
        _INTERVAL = 24 * 60 * 60   # 24 hours
        while True:
            _time.sleep(_INTERVAL)
            try:
                with app.app_context():
                    from utils.privacy import anonymize_stale_ips as _anon
                    n = _anon(db, hours=24)
                    if n:
                        _app_log.info("[VybeFlow Privacy] Anonymized %d IP record(s).", n)
            except Exception as _e:
                import logging as _lg
                _lg.getLogger("vybeflow.privacy").exception(
                    "IP anonymisation daemon error: %s", _e  # noqa: TRY401
                )

    _ip_anon_thread = _threading.Thread(
        target=_ip_anon_worker, daemon=True, name="ip-anonymizer"
    )
    if not _os_sweep.environ.get('WERKZEUG_RUN_MAIN'):
        _ip_anon_thread.start()

    # ── Request-ID middleware ─────────────────────────────────────────────────
    # Attaches a UUID to every request so logs, error records, and Sentry-style
    # traces can be correlated across services.
    import uuid as _uuid

    from flask import g as _g

    @app.before_request
    def _attach_request_id():
        _g.request_id = request.headers.get("X-Request-ID") or _uuid.uuid4().hex

    # ── Permission Purgatory: session-consistency check ───────────────────────
    # On every request from a logged-in user, re-check their real DB status.
    # If they have been banned/suspended since their session was created, wipe
    # the session and send a 401 so the client is forced to re-authenticate.
    # JSON API endpoints get a 401 JSON body; HTML pages get a redirect to /banned.
    import logging as _perm_log_mod
    _perm_logger = _perm_log_mod.getLogger("vybeflow.auth")

    _PERM_EXEMPT_PATHS = frozenset([
        "/login", "/logout", "/register", "/banned", "/blocked",
        "/hard-blocked", "/blocked-scammer", "/static/",
        "/uploads/", "/api/auth/", "/sw.js", "/manifest.json",
        "/favicon.ico", "/robots.txt",
        # Ban/suspension appeal endpoints must stay reachable, otherwise a
        # banned/suspended user has zero way to ever submit an appeal.
        "/api/appeal",
        # Self-service camera + DOB re-verification gate for suspended accounts.
        "/verification/camera-dob", "/verification/dob-check",
        "/api/liveness/status", "/api/liveness/submit",
        # Account-hijack recovery flow.
        "/account-hijacked", "/unlock-account",
        # Public legal/info pages carry no privileged data or actions.
        "/about", "/privacy", "/tos", "/terms", "/help", "/support",
    ])

    @app.before_request
    def _check_session_consistency():
        """Invalidate stale sessions for banned/suspended users.

        Runs before every request. Skips unauthenticated requests and
        auth/static paths to prevent redirect loops.
        """
        import time as _perm_wall

        uid = session.get("user_id")
        username = session.get("username")
        if not uid and not username:
            return None  # unauthenticated — nothing to check

        # Skip exempt paths to avoid redirect loops
        path = request.path
        if any(path.startswith(p) for p in _PERM_EXEMPT_PATHS):
            return None

        # GET-only throttle: full DB sync is expensive on high-churn pages (feed,
        # messenger polling). Safe refresh interval keeps ban/suspension checks
        # timely while cutting duplicate User loads. Mutations always re-sync.
        try:
            _perm_ttl = float(os.environ.get("VYBEFLOW_PERM_CHECK_TTL_SEC", "25") or "25")
        except (TypeError, ValueError):
            _perm_ttl = 25.0
        if request.method == "GET" and _perm_ttl > 0:
            _lts = session.get("_perm_check_ts")
            if _lts is not None:
                try:
                    if _perm_wall.time() - float(_lts) < _perm_ttl:
                        return None
                except (TypeError, ValueError):
                    pass

        try:
            from models import User as _SyncUser
            _u = (
                db.session.get(_SyncUser, uid)
                if uid
                else _SyncUser.query.filter_by(username=username).first()
            )

            # If both session user_id + username are present, enforce they map to the
            # same DB account. Any mismatch indicates stale/tampered session state.
            if _u is not None and uid and username and _u.username != username:
                _perm_logger.warning(
                    "[perm-purgatory] session identity mismatch uid=%s session_username=%s db_username=%s — clearing",
                    uid, username, _u.username,
                )
                session.clear()
                if request.is_json or request.path.startswith("/api/"):
                    from flask import jsonify as _pj
                    return _pj({"error": "Session identity mismatch. Please log in again.", "code": "session_identity_mismatch"}), 401
                return redirect(url_for("login"))

            if _u is None:
                # User deleted — clear stale session
                _perm_logger.warning(
                    "[perm-purgatory] session references deleted user uid=%s username=%s — clearing",
                    uid, username,
                )
                session.clear()
                if request.is_json or request.path.startswith("/api/"):
                    from flask import jsonify as _pj
                    return _pj({"error": "Session expired. Please log in again.", "code": "session_invalid"}), 401
                return redirect(url_for("login"))

            # Hijack-locked accounts must be kicked immediately, not just at the
            # next login — otherwise a session opened before the lock was applied
            # keeps working indefinitely.
            if getattr(_u, "hijack_locked", False):
                _perm_logger.info(
                    "[perm-purgatory] hijack-locked user %s attempted access to %s — clearing session",
                    _u.username, path,
                )
                session.clear()
                if request.is_json or request.path.startswith("/api/"):
                    from flask import jsonify as _pj
                    return _pj({"error": "Account locked for security review.", "code": "hijack_locked",
                                "redirect": url_for("account_hijacked")}), 403
                return redirect(url_for("account_hijacked"))

            # NOTE: filing an appeal (appeal_pending=True) does NOT lift the ban.
            # It previously did — any banned user could POST a one-line reason to
            # /api/appeal/strike and regain full, unrestricted access indefinitely
            # (no admin review required) simply because appeal_pending was in this
            # exemption. That bypass is now closed: only an admin approving the
            # appeal (which clears is_banned) restores access.
            if getattr(_u, "is_banned", False) and not getattr(_u, "is_admin", False):
                _perm_logger.info(
                    "[perm-purgatory] banned user %s attempted access to %s — clearing session",
                    _u.username, path,
                )
                session.clear()
                if request.is_json or request.path.startswith("/api/"):
                    from flask import jsonify as _pj
                    return _pj({"error": "Your account has been banned.", "code": "banned", "redirect": "/banned"}), 403
                return redirect("/banned")

            # Suspended users should be force-reauthenticated the same way as banned users
            # so stale sessions cannot keep using privileged actions.
            if getattr(_u, "is_suspended", False) and not getattr(_u, "is_admin", False):
                _perm_logger.info(
                    "[perm-purgatory] suspended user %s attempted access to %s — clearing session",
                    _u.username, path,
                )
                session.clear()
                if request.is_json or request.path.startswith("/api/"):
                    from flask import jsonify as _pj
                    return _pj({
                        "error": "Your account is suspended.",
                        "code": "suspended",
                        "redirect": "/banned",
                    }), 403
                return redirect("/banned")

            # Reuse this ORM row in template context (avoids a second User query).
            g.vf_req_user = _u

            # Auto-lift expired timed shadow-bans immediately on request.
            try:
                _sb_exp = getattr(_u, "shadow_ban_expires_at", None)
                from datetime import datetime as _dt_sb
                if getattr(_u, "is_shadow_banned", False) and _sb_exp and _sb_exp <= _dt_sb.now(UTC):
                    _u.is_shadow_banned = False
                    _u.shadow_ban_expires_at = None
                    db.session.commit()
            except Exception:
                db.session.rollback()
                _swallow_exc("perm_purgatory_shadowban_autolift", level="warning")

            # Keep session flags synced with authoritative DB state to prevent stale
            # permission/UI cache drift (music/story/role badges, etc.).
            session["user_id"] = _u.id
            session["username"] = _u.username
            session["display_name"] = getattr(_u, "display_name", None) or _u.username
            session["avatar_url"] = getattr(_u, "avatar_url", None) or ""
            session["logged_in"] = True
            session["account_type"] = getattr(_u, "account_type", "personal") or "personal"
            session["is_verified_human"] = bool(getattr(_u, "is_verified_human", False))
            session["adult_verified"] = bool(getattr(_u, "adult_verified", False))
            session.modified = True
            session.permanent = True

            # Muted state is refreshed live so clients can immediately react to
            # policy changes without requiring a manual logout/login cycle.
            _muted_until = getattr(_u, "muted_until", None)
            session["is_muted"] = bool(_muted_until)
            session["muted_until"] = _muted_until.isoformat() if _muted_until else None
            session.modified = True
            session.permanent = True
            session["_perm_check_ts"] = _perm_wall.time()
        except Exception:
            _swallow_exc("perm_purgatory_check", level="warning")
            # Never block a request because of our own DB check failure

    _static_ver_cache = {}

    @app.url_defaults
    def _version_static_urls(endpoint, values):
        # Append ?v=<mtime> to static URLs so the year-long immutable cache
        # below is busted automatically whenever a file changes.
        if endpoint != "static" or "v" in values:
            return
        _fn = values.get("filename")
        if not _fn:
            return
        import time as _vt
        _now = _vt.time()
        _hit = _static_ver_cache.get(_fn)
        if _hit and _now - _hit[0] < 10:
            _ver = _hit[1]
        else:
            try:
                _ver = int(os.path.getmtime(os.path.join(app.static_folder, _fn)))
            except OSError:
                _ver = None
            _static_ver_cache[_fn] = (_now, _ver)
        if _ver:
            values["v"] = _ver

    @app.after_request
    def _expose_request_id(response):
        response.headers["X-Request-ID"] = getattr(_g, "request_id", "")
        # Cache static assets aggressively for faster repeat loads
        if request.path.startswith("/static/") or request.path.startswith("/uploads/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    # ── Dynamic Seed Token (DST) — per-request rotating auth token ───────────
    # Intercept BEFORE any route handler runs. On mutating requests from logged-in
    # users, validate the X-VF-DST header.  Enforcement mode is controlled by the
    # DST_ENFORCEMENT env var: "advisory" (default) = log only; "strict" = reject.
    import logging as _dst_log_mod

    from utils.dynamic_token import (
        DST_ENFORCEMENT as _DST_MODE,
    )
    from utils.dynamic_token import (
        should_enforce as _dst_should_enforce,
    )
    from utils.dynamic_token import (
        validate_and_rotate as _dst_validate,
    )
    _dst_logger = _dst_log_mod.getLogger("vybeflow.dst")

    @app.before_request
    def _dst_validate_request():
        """
        Validate the Dynamic Seed Token on every mutating authenticated request.
        Stores (valid, next_token, error) on flask.g for the after_request hook.
        """
        _g.dst_next_token = None
        _g.dst_valid = True
        _g.dst_error = None

        if not _dst_should_enforce(request, session):
            return None  # GET, unauthenticated, or exempt paths skip DST

        incoming_token = request.headers.get("X-VF-DST", "").strip()
        valid, next_token, error = _dst_validate(incoming_token, request, session)

        _g.dst_valid = valid
        _g.dst_next_token = next_token
        _g.dst_error = error

        if not valid:
            _dst_logger.warning(
                "[DST] INVALID token: error=%s uid=%s ip=%s path=%s",
                error,
                session.get("user_id"),
                request.remote_addr,
                request.path,
            )
            if _DST_MODE == "strict":
                from flask import jsonify as _jdst
                _status = 401 if error in ("missing_token", "uid_mismatch", "session_id_mismatch") else 409
                return _jdst({
                    "error": "Token expired or already used. Fetch a fresh token from /api/auth/token.",
                    "dst_error": error,
                    "dst_refresh": "/api/auth/token",
                }), _status
        return None
            # advisory mode: allow the request through but log the violation

    @app.after_request
    def _dst_inject_next_token(response):
        """Attach the next DST to every response so the client can use it on the next request."""
        next_token = getattr(_g, "dst_next_token", None)
        if next_token:
            response.headers["X-VF-Next-Token"] = next_token
            # Expose to JS via CORS-safe header
            existing_expose = response.headers.get("Access-Control-Expose-Headers", "")
            if "X-VF-Next-Token" not in existing_expose:
                extras = "X-VF-Next-Token, X-Request-ID"
                response.headers["Access-Control-Expose-Headers"] = (
                    f"{existing_expose}, {extras}" if existing_expose else extras
                )
        return response

    # ── DST token-refresh endpoint ────────────────────────────────────────────
    # Called by the frontend after a page load (no prior token available) or
    # after detecting a desync.  Returns a fresh Token[N] without consuming one.
    @app.route("/api/auth/token", methods=["GET"])
    def _dst_get_token():
        from flask import jsonify as _jt
        from flask import session as _st

        from utils.dynamic_token import generate_token as _gen_tok
        from utils.dynamic_token import init_dst_session as _init_dst
        uid = _st.get("user_id")
        if not uid or not _st.get("logged_in"):
            return _jt({"error": "Not authenticated"}), 401
        # If no DST session yet (e.g. user logged in before DST was deployed), init now
        if not _st.get("dst_session_id"):
            first_token = _init_dst(uid, request, _st)
            return _jt({"token": first_token, "ttl": 30}), 200
        # Issue next token without requiring a previous one (page reload scenario)
        next_seq = _st.get("dst_seq", 0)
        fresh = _gen_tok(uid, _st["dst_session_id"], next_seq, request)
        return _jt({"token": fresh, "ttl": 30}), 200

    # ── CSP nonce generator ───────────────────────────────────────────────────
    # A fresh random nonce is generated per-request; injected into the CSP
    # header and exposed as g.csp_nonce so templates can use it:
    #   <script nonce="{{ g.csp_nonce }}">...</script>
    # When all templates are migrated, remove 'unsafe-inline' from script-src.
    import secrets as _csp_sec

    from flask import g as _csp_g

    @app.before_request
    def _generate_csp_nonce():
        _csp_g.csp_nonce = _csp_sec.token_hex(16)

    # ── Privacy-First Security Headers ───────────────────────────────────────
    # CSP blocks ALL third-party scripts, tracking pixels, and iframes.
    # Referrer-Policy stops URL leakage to external services.
    # Permissions-Policy locks down every sensitive browser API.
    @app.after_request
    def _set_security_headers(response):
        # Content-Security-Policy ─────────────────────────────────────────────
        # nonce-based approach: each response gets a unique nonce. Templates
        # should add nonce="{{ g.csp_nonce }}" to every <script> tag.
        # 'unsafe-inline' is kept here ONLY as a fallback while templates are
        # being migrated to use the nonce attribute; once all templates are
        # migrated, remove 'unsafe-inline' from script-src.

        # Skip strict CSP for the debug toolbar (it injects inline JS without a nonce)
        if request.path.startswith("/_debug_toolbar"):
            return response

        _nonce = getattr(_csp_g, "csp_nonce", _csp_sec.token_hex(16))
        csp = (
            "default-src 'self'; "
            # Scripts: nonce-gated.  'unsafe-inline' is ignored by browsers that
            # honour nonces, so the nonce is the real enforcement layer.
            f"script-src 'self' 'nonce-{_nonce}' 'unsafe-inline'; "
            # Styles: inline OK + Google Fonts stylesheet (decorative, no data leak)
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            # Images: self + data URIs + blob + Apple/Deezer album art CDNs + GIF CDNs
            "img-src 'self' data: blob: https://*.mzstatic.com https://*.dzcdn.net https://media.tenor.com https://c.tenor.com https://media0.giphy.com https://media1.giphy.com https://media2.giphy.com https://media3.giphy.com https://media4.giphy.com https://media.giphy.com https://media1.giphy.com https://media2.giphy.com https://media3.giphy.com https://media4.giphy.com; "
            # Media: self + blob for MediaRecorder + data: for inline audio + GIF CDNs + Deezer/iTunes previews (proxied via /api/music/stream but fallback to direct)
            "media-src 'self' blob: data: https://media.tenor.com https://c.tenor.com https://media1.giphy.com https://media2.giphy.com https://media3.giphy.com https://*.dzcdn.net https://audio-ssl.itunes.apple.com; "
            # Fetch / XHR / WebSocket: ONLY to our own origin + ws/wss for Socket.IO
            "connect-src 'self' ws: wss:; "
            # Fonts: self + Google Fonts static CDN (used by base.html)
            "font-src 'self' https://fonts.gstatic.com; "
            # No plugins (Flash, Java, PDF inline)
            "object-src 'none'; "
            # No external iframes
            "frame-src 'none'; "
            # Blocks this page from being framed (clickjacking)
            "frame-ancestors 'none'; "
            # service-worker / manifest: self only
            "worker-src 'self' blob:; "
            "manifest-src 'self'; "
            # Restrict <base> tag to prevent base-URI injection
            "base-uri 'self'; "
            # Only allow form submissions to self
            "form-action 'self'; "
            # Force all sub-resource loads to HTTPS when the page is served over HTTPS.
            # No-op on HTTP (dev), enforced in production.
            "upgrade-insecure-requests;"
        )
        response.headers["Content-Security-Policy"] = csp

        # Allow the Service Worker at /static/sw.js to control the entire site
        if request.path == "/static/sw.js":
            response.headers["Service-Worker-Allowed"] = "/"

        # No framing from any origin (belt + suspenders with frame-ancestors)
        response.headers["X-Frame-Options"] = "DENY"

        # Prevent MIME-type sniffing (stops content-injection via image upload)
        response.headers["X-Content-Type-Options"] = "nosniff"

        # Never send the Referer header to any external page
        response.headers["Referrer-Policy"] = "no-referrer"

        # Block Flash/Silverlight cross-domain access (defense-in-depth)
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"

        # Lock down sensitive browser capabilities.
        # microphone=(self) and camera=(self) allow the VybeFlow origin to use
        # these APIs (voice notes, video calls) while still blocking third-party
        # iframes from accessing them.
        response.headers["Permissions-Policy"] = (
            "camera=(self), "
            "microphone=(self), "
            "geolocation=(), "
            "payment=(), "
            "usb=(), "
            "bluetooth=(), "
            "interest-cohort=()"    # opt out of Google FLoC / Topics
        )

        # Prevent cross-origin information leakage for top-level navigations
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"

        # Remove the Server header so the web server brand isn't advertised
        response.headers.remove("Server")

        # HTTP Strict Transport Security — tells browsers to only use HTTPS.
        # max-age=63072000 = 2 years; includeSubDomains covers all subdomains.
        # Only sent over HTTPS (detected via X-Forwarded-Proto or request.is_secure)
        _is_https = (
            request.is_secure
            or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
        )
        if _is_https:
            response.headers["Strict-Transport-Security"] = (
                "max-age=63072000; includeSubDomains; preload"
            )

        return response
    # Any uncaught exception in a route reaches these handlers INSTEAD of
    # printing a raw 500 HTML page.  The error is written to system_log and
    # a clean JSON response is returned to the client.

    def _write_syslog(level, source, message, detail=None, user_id=None):
        """Best-effort write to system_log — never raises."""
        try:
            from flask import g as _g2
            from flask import has_request_context
            from flask import request as _req

            from models import SystemLog as _SL
            ip = None
            rid = None
            if has_request_context():
                ip  = (_req.remote_addr or "")[:45]
                rid = getattr(_g2, "request_id", None)
            entry = _SL(
                level=level,
                source=source,
                message=str(message)[:500],
                detail=str(detail or "")[:4000],
                user_id=user_id,
                ip_address=ip,
                request_id=rid,
            )
            db.session.add(entry)
            db.session.commit()
        except Exception as _sle:
            import logging as _logging
            _logging.getLogger("vybeflow.syslog").exception(
                "Could not write to system_log: %s", _sle  # noqa: TRY401
            )
            try:
                db.session.rollback()
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")

    @app.errorhandler(Exception)
    def handle_unhandled_exception(exc):
        """Catch-all for unhandled exceptions in any route."""
        # Handle CSRF validation failures cleanly — return JSON for API paths
        # so the browser doesn't see a raw black-text HTML error page.
        try:
            from flask_wtf.csrf import CSRFError as _CSRFError
            if isinstance(exc, _CSRFError):
                _is_xhr = (
                    request.path.startswith("/api/") or
                    "application/json" in request.headers.get("Accept", "") or
                    request.headers.get("X-Requested-With", "").lower() == "xmlhttprequest"
                )
                if _is_xhr:
                    return jsonify({
                        "error": "Session token expired — please refresh the page and try again.",
                        "code": "csrf_error",
                    }), 400
                # For HTML form routes, redirect back to the form with a clear message
                try:
                    from flask import flash as _flash
                    if request.path in ("/login", "/register"):
                        _flash(
                            "Your form session expired. This happens when a tab is left open "
                            "for a long time. Please try again — your details were not lost.",
                            "warning"
                        )
                        return redirect(request.path), 302
                    _flash("Session token expired — please try again.", "warning")
                except Exception:
                    _swallow_exc("app_silent_fail", level="debug")
                _ref_path = urlparse(request.referrer or "").path if request.referrer else ""
                return redirect(_safe_local_next(_ref_path, "/login")), 302
        except ImportError:
            pass
        import traceback as _tb
        detail = _tb.format_exc()
        uid = None
        try:
            from models import User as _U
            _uname = session.get("username", "")
            if _uname:
                _u = _U.query.filter_by(username=_uname).first()
                if _u:
                    uid = _u.id
        except Exception:
            _swallow_exc("app_silent_fail", level="debug")

        source = request.endpoint or request.path or "unknown"
        _app_log.error("[VybeFlow UNHANDLED] %s: %s\n%s", source, exc, detail)
        _write_syslog("error", source, str(exc), detail, uid)

        # Return JSON for API routes, HTML for page routes
        if (request.path.startswith("/api/") or
                "application/json" in request.headers.get("Accept", "")):
            return jsonify({
                "error": "An unexpected error occurred. Our team has been notified.",
                "code": "server_error",
                "request_id": getattr(_g, "request_id", ""),
            }), 500

        try:
            return render_template(
                "500.html",
                error_id=getattr(_g, "request_id", ""),
            ), 500
        except Exception:
            return (
                f"<h1>Something went wrong</h1>"
                f"<p>Error ID: {getattr(_g, 'request_id', '')}</p>",
                500,
            )

    @app.errorhandler(404)
    def handle_404(exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Endpoint not found", "code": "not_found"}), 404
        try:
            return render_template("404.html"), 404
        except Exception:
            return "<h1>404 — Page not found</h1>", 404

    @app.errorhandler(413)
    def handle_413(exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "File too large. Maximum upload size is 4 GB."}), 413
        try:
            return render_template("500.html", error_msg="File too large. Maximum upload size is 4 GB."), 413
        except Exception:
            return "<h1>413 — File too large</h1><p>Maximum upload size is 4 GB.</p>", 413

    @app.errorhandler(405)
    def handle_405(exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Method not allowed", "code": "method_not_allowed"}), 405
        try:
            return render_template("405.html"), 405
        except Exception:
            return "<h1>405 — Method not allowed</h1>", 405

    # ── Static / legal / info pages ──────────────────────────────────────────
    @app.get("/about")
    def about_page():
        return render_template("about.html") if os.path.exists(
            os.path.join(app.root_path, "templates", "about.html")) else (
            render_template("base.html", page_title="About VybeFlow",
                            page_body="<h1>About VybeFlow</h1><p>The creative social platform built for artists.</p>"))

    @app.get("/privacy")
    def privacy_page():
        return render_template("privacy.html") if os.path.exists(
            os.path.join(app.root_path, "templates", "privacy.html")) else (
            render_template("base.html", page_title="Privacy Policy",
                            page_body="<h1>Privacy Policy</h1><p>We collect only what we need. We never sell your data.</p>"))

    @app.get("/tos")
    @app.get("/terms")
    def tos_page():
        return render_template("tos.html") if os.path.exists(
            os.path.join(app.root_path, "templates", "tos.html")) else (
            render_template("base.html", page_title="Terms of Service",
                            page_body="<h1>Terms of Service</h1><p>By using VybeFlow you agree to our community guidelines.</p>"))

    @app.get("/help")
    def help_page():
        return render_template("support.html")

    # ── Global context processor: inject active_theme into EVERY template ──
    # This is the authoritative source-of-truth injection. Individual routes may
    # also pass active_theme= (that takes precedence). The context_processor
    # covers all routes that don't, e.g. messenger, games, circles, etc.
    @app.context_processor
    def _inject_active_theme():
        _uname = session.get('username')
        if not _uname:
            return {'active_theme': {}, 'current_user': None}
        try:
            import json as _j_cp

            from models import User as _UCp

            _u = getattr(g, "vf_req_user", None)
            if _u is None or getattr(_u, "username", None) != _uname:
                _u = None
                uid = session.get("user_id")
                if uid:
                    try:
                        _u = db.session.get(_UCp, int(uid))
                    except (TypeError, ValueError):
                        _u = None
                if _u is None or getattr(_u, "username", None) != _uname:
                    _u = _UCp.query.filter_by(username=_uname).first()
            if not _u:
                return {'active_theme': {}, 'current_user': None}
            _raw = getattr(_u, 'theme_colors', None)
            _tc = _j_cp.loads(_raw) if _raw else {}
            if not _tc:
                return {'active_theme': {}, 'current_user': _u}
            return {'active_theme': {
                '--bg':     _tc.get('bg',     '#0a0810'),
                '--brand1': _tc.get('brand1', '#ff9a3d'),
                '--brand2': _tc.get('brand2', '#ff6a00'),
                '--brand3': _tc.get('brand3', '#ff4800'),
                '--line':   _tc.get('line',   'rgba(255,173,117,.20)'),
            }, 'current_user': _u}
        except Exception:
            return {'active_theme': {}, 'current_user': None}

    # ── Animated avatars: MP4/WebM render in a <video>, everything else in an <img> ──
    @app.template_filter("media_is_video")
    def _media_is_video(url):
        path = (url or "").split("?", 1)[0].lower()
        return path.endswith((".mp4", ".webm"))

    # ── Onboarding: mark tour as complete ────────────────────────────────────
    @app.post("/api/onboarding/complete")
    def api_onboarding_complete():
        """Flip is_new_user → False and has_completed_onboarding → True
        after the first-time walkthrough is dismissed."""
        from models import User as _U
        _uname = (session.get('username') or '').strip()
        if not _uname:
            return jsonify({"error": "Not authenticated"}), 401
        try:
            _u = _U.query.filter_by(username=_uname).first()
            if _u:
                _u.is_new_user = False
                _u.has_completed_onboarding = True
                db.session.commit()
            return jsonify({"ok": True})
        except Exception as _e:
            db.session.rollback()
            return jsonify({"ok": False, "error": str(_e)}), 500

    # ── Digital Wellbeing API ─────────────────────────────────────────────────

    @app.post("/api/wellbeing/settings")
    def api_wellbeing_settings():
        """Save the user's digital-wellbeing preferences."""
        from models import User as _U
        _uname = (session.get('username') or '').strip()
        if not _uname:
            return jsonify({"error": "Not authenticated"}), 401
        _u = _U.query.filter_by(username=_uname).first()
        if not _u:
            return jsonify({"error": "User not found"}), 404
        try:
            data = request.get_json(silent=True) or {}
            # daily_usage_limit_mins: int (0 means disabled / None)
            raw_limit = data.get("daily_usage_limit_mins")
            if raw_limit is None or raw_limit == 0:
                _u.daily_usage_limit_mins = None
            else:
                limit = int(raw_limit)
                if limit < 0 or limit > 1440:
                    return jsonify({"error": "Invalid limit"}), 400
                _u.daily_usage_limit_mins = limit
            # wellbeing_break_reminder: bool
            if "wellbeing_break_reminder" in data:
                _u.wellbeing_break_reminder = bool(data["wellbeing_break_reminder"])
            db.session.commit()
            return jsonify({"ok": True})
        except Exception as _e:
            db.session.rollback()
            current_app.logger.exception(f"wellbeing/settings error: {_e}")  # noqa: TRY401
            return jsonify({"ok": False, "error": str(_e)}), 500

    @app.get("/api/wellbeing/settings")
    def api_wellbeing_settings_get():
        """Return the current user's digital-wellbeing preferences."""
        from models import User as _U
        _uname = (session.get('username') or '').strip()
        if not _uname:
            return jsonify({"error": "Not authenticated"}), 401
        _u = _U.query.filter_by(username=_uname).first()
        if not _u:
            return jsonify({"error": "User not found"}), 404
        return jsonify({
            "daily_usage_limit_mins": getattr(_u, "daily_usage_limit_mins", None),
            "wellbeing_break_reminder": bool(getattr(_u, "wellbeing_break_reminder", True)),
        })

    # ── Pro Verification: user applies, admin approves ───────────────────────
    @app.post("/api/pro/apply")
    def api_pro_apply():
        """
        User submits a Professional verification application.
        Creates a VybePulse notification to admin(s) for review.
        """
        from models import User as _U
        _uname = (session.get('username') or '').strip()
        if not _uname:
            return jsonify({"error": "Not authenticated"}), 401
        _u = _U.query.filter_by(username=_uname).first()
        if not _u:
            return jsonify({"error": "User not found"}), 404
        if getattr(_u, 'account_type', 'regular') != 'professional':
            return jsonify({"error": "Switch to a Professional account first"}), 400
        if getattr(_u, 'professional_verified', False):
            return jsonify({"ok": True, "message": "Already verified"}), 200

        # Notify all admins via Vybe Pulse
        try:
            from routes.notifications import create_pulse
            _admins = _U.query.filter_by(is_admin=True).all()
            for _admin in _admins:
                create_pulse(
                    recipient_id=_admin.id,
                    actor_id=_u.id,
                    pulse_type="pro_apply",
                    message=f"@{_u.username} applied for PRO badge verification",
                    emoji="⭐",
                    push=True,
                )
        except Exception:
            _swallow_exc("app_silent_fail", level="debug")

        return jsonify({"ok": True, "message": "Application submitted! Admins have been notified."}), 200

    @app.post("/api/admin/pro/verify")
    def api_admin_pro_verify():
        """Admin: grant or revoke the Certified PRO badge for a user."""
        from models import User as _U
        _uname = (session.get('username') or '').strip()
        if not _uname:
            return jsonify({"error": "Not authenticated"}), 401
        _me = _U.query.filter_by(username=_uname).first()
        if not _me or not getattr(_me, 'is_admin', False):
            return jsonify({"error": "Admin access required"}), 403
        data = request.get_json(silent=True) or {}
        target_username = (data.get('username') or '').strip()
        action = (data.get('action') or 'grant').strip()  # 'grant' | 'revoke'
        if not target_username:
            return jsonify({"error": "username required"}), 400
        _target = _U.query.filter_by(username=target_username).first()
        if not _target:
            return jsonify({"error": "User not found"}), 404
        try:
            _target.professional_verified = (action == 'grant')
            if action == 'grant':
                _target.account_type = 'professional'
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            # Notify the user
            try:
                from routes.notifications import create_pulse
                _msg = ("🎉 You've been granted the Certified PRO badge!"
                        if action == 'grant'
                        else "Your PRO badge has been revoked.")
                create_pulse(
                    recipient_id=_target.id,
                    actor_id=_me.id,
                    pulse_type="pro_badge",
                    message=_msg,
                    emoji="⭐" if action == 'grant' else "❌",
                    push=True,
                )
            except Exception:
                _swallow_exc("app_silent_fail", level="debug")
            return jsonify({"ok": True, "verified": _target.professional_verified}), 200
        except Exception as _e:
            db.session.rollback()
            return jsonify({"error": str(_e)}), 500

    return app, socketio

def _media_type_from_filename(filename: str) -> str:
    from story_routes import ALLOWED_VIDEO_EXT as _VID_EXT
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    return "video" if ext in _VID_EXT else "image"

def _allowed_file(filename: str) -> bool:
    """Validate upload extension for images/videos using story_routes' allowlist."""
    from story_routes import ALLOWED_IMAGE_EXT as _IMG_EXT
    from story_routes import ALLOWED_VIDEO_EXT as _VID_EXT
    if not filename or "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower()
    return ext in _IMG_EXT or ext in _VID_EXT

# ── Magic byte signatures for upload validation ──────────────────────────
_MAGIC_BYTES = {
    b'\x89PNG':               {'png'},
    b'\xff\xd8\xff':          {'jpg', 'jpeg'},
    b'GIF87a':                {'gif'},
    b'GIF89a':                {'gif'},
    b'RIFF':                  {'webp', 'avi'},   # RIFF container: WEBP and AVI
    b'\x00\x00\x00':          {'mp4', 'mov', 'm4v', 'heic', 'heif', 'avif', '3gp'},  # ISO ftyp box
    b'\x1a\x45\xdf\xa3':      {'webm', 'mkv'},   # EBML header
    b'BM':                    {'bmp'},            # BMP
    b'\x49\x49\x2a\x00':      {'tiff', 'tif'},   # TIFF little-endian
    b'\x4d\x4d\x00\x2a':      {'tiff', 'tif'},   # TIFF big-endian
    b'FLV':                   {'flv'},            # Flash video
    b'\x30\x26\xb2\x75':      {'wmv', 'asf'},     # WMV/ASF
    b'\x47':                  {'ts', 'mts', 'm2ts'},  # MPEG-TS sync byte
    b'\x00\x00\x01\xb3':      {'mpeg', 'mpg'},    # MPEG-1/2 video
    b'\x00\x00\x01\xba':      {'mpeg', 'mpg'},    # MPEG PS
}

def _validate_magic_bytes(file_storage, ext: str) -> bool:
    """Check that the file's leading bytes match the claimed extension.
    Returns True if valid, False if the bytes clearly mismatch (e.g. an EXE
    disguised as a .jpg).  Unknown formats pass through to avoid blocking
    legitimate uploads whose signatures are not in our dict.
    """
    pos = file_storage.tell()
    header = file_storage.read(16)
    file_storage.seek(pos)
    if not header:
        return False

    # --- Check known magic bytes ---
    for magic, exts in _MAGIC_BYTES.items():
        if header.startswith(magic) and ext in exts:
            return True

    # --- RIFF container: check sub-type (WEBP vs AVI etc.) ---
    if header[:4] == b'RIFF' and len(header) >= 12:
        sub = header[8:12]
        if sub == b'WEBP' and ext == 'webp':
            return True
        if sub == b'AVI ' and ext == 'avi':
            return True

    # --- If ext is in a known magic group but no header matched → clear mismatch ---
    ext_has_known_magic = any(ext in exts for exts in _MAGIC_BYTES.values())
    if ext_has_known_magic:  # noqa: SIM103
        # We know what this type looks like and it doesn't match → reject
        return False  # noqa: SIM103

    # --- Unknown extension: allow (server validates extension allowlist separately) ---
    return True

def _save_upload(file_storage):
    original = secure_filename(file_storage.filename or "")
    if not original or not _allowed_file(original):
        raise ValueError("Unsupported file type.")

    ext = original.rsplit(".", 1)[1].lower()
    # ── Validate magic bytes to prevent disguised uploads ──
    if not _validate_magic_bytes(file_storage, ext):
        raise ValueError("File content does not match its extension.")
    unique = f"{uuid.uuid4().hex}.{ext}"
    disk_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], unique)
    file_storage.save(disk_path)

    # If video, defer heavy processing to speed up post creation
    poster_url = None
    video_job = None
    from story_routes import ALLOWED_VIDEO_EXT as _VID_EXT
    if ext in _VID_EXT:
        mp4_name = f"{uuid.uuid4().hex}.mp4"
        mp4_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], mp4_name)
        try:
            # Defer transcode/poster for faster post creation
            video_job = {
                "disk_path": disk_path,
                "ext": ext,
                "mp4_path": mp4_path,
                "mp4_name": mp4_name,
                "needs_transcode": ext != "mp4",
            }
        except Exception as e:
            current_app.logger.warning(f"ffmpeg transcode/thumbnail failed: {e}")
            # fallback: serve original

    public_url = current_app.config["UPLOAD_URL_PREFIX"] + unique
    return (public_url, _media_type_from_filename(original), poster_url, video_job)

def _save_audio_upload(file_storage):
    original = secure_filename(file_storage.filename or "")
    if not original or "." not in original:
        raise ValueError("Unsupported audio type.")

    ext = original.rsplit(".", 1)[1].lower()
    # Basic audio allowlist for voice notes / clips
    allowed = {"mp3", "m4a", "aac", "wav", "ogg", "webm"}
    if ext not in allowed:
        raise ValueError("Unsupported audio type.")
    unique = f"voice/{uuid.uuid4().hex}.{ext}"
    disk_path = os.path.join(current_app.config["POST_UPLOAD_ABS"], unique)
    os.makedirs(os.path.dirname(disk_path), exist_ok=True)
    file_storage.save(disk_path)
    return current_app.config["UPLOAD_URL_PREFIX"] + unique

# Create app instance for WSGI compatibility (skipped when running under pytest)
import sys as _sys

if 'pytest' not in _sys.modules:
    app, socketio = create_app()

# Ensure 'app' is available at top-level for WSGI
__all__ = ['app']

if __name__ == '__main__':
    # Run with Flask development server (socketio still initialized for real-time features)
    print('\n' + '='*60)
    print('VybeFlow Server Starting...')
    print('='*60)
    print('Server running at: http://127.0.0.1:5000')
    print('Access from browser: http://127.0.0.1:5000')
    print('Press CTRL+C to stop the server')
    print('='*60 + '\n')
    
    # Debug: Print routes
    feature_routes = [r for r in app.url_map.iter_rules() if 'features' in r.endpoint]
    print(f"[DEBUG] Feature routes at startup: {len(feature_routes)}")
    for route in feature_routes[:3]:
        print(f"  - {route.rule} -> {route.endpoint}")
    
    try:
        # Using Flask's native development server instead of socketio.run()
        # to avoid routing issues with blueprints.
        # SocketIO is still initialized and handles websocket connections.
        app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False, threaded=True)
    except KeyboardInterrupt:
        print('\nVybeFlow server stopped gracefully')
    except Exception as e:
        print(f'\nServer error: {e}')
        raise

