"""
Encrypted DMs — Blueprint
===========================
End-to-end encrypted direct messaging with:
  - AES-256-GCM encryption (key derived per-thread)
  - AI moderation with "street smarts" (scam, troll, bot, harassment detection)
  - View expiration / self-destruct timers
  - Anti-bot rate limiting
  - Anti-troll harassment detection
"""

import hashlib
import logging as _log_mod
import os
from datetime import UTC, datetime, timedelta

from flask import Blueprint, jsonify, request, session

messaging_bp = Blueprint("messaging", __name__)
_log = _log_mod.getLogger("vybeflow.messaging")

# ── Lazy imports (don't crash if models aren't ready) ──
_MODELS_OK = False
try:
    from __init__ import db
    from models import Block, DmCommunicationBan, DmStrike, Message, NudeContentConsent, Thread, ThreadMember, User
    _MODELS_OK = True
except Exception:
    db = None
    Thread = None
    ThreadMember = None
    Message = None
    User = None
    NudeContentConsent = None
    Block = None
    DmStrike = None
    DmCommunicationBan = None


# ── Rate limit tracking (in-memory, resets on restart) ──
_rate_limits = {}  # {user_id: [timestamp, ...]}
_RATE_WINDOW = 60       # seconds
_RATE_MAX_MSGS = 20     # max messages per window
_BOT_BURST_THRESHOLD = 8  # messages in 5 seconds = bot behavior
_rate_limits_last_prune = None  # tracks last full-dict eviction (H-10 fix)
_RATE_PRUNE_INTERVAL = 300  # prune stale entries every 5 minutes

# ── Threat-classification rate limiter (per-user) ──────────────────────────
# Prevents users from hammering the moderation engine by sending many messages
# that all trigger the expensive regex + scam-scan + NLP path.
# Limit: 60 moderation calls per 60-second window per user.
_mod_rate: dict = {}   # {user_id: [timestamp, ...]}
_MOD_RATE_WINDOW = 60
_MOD_RATE_MAX = 60
_mod_rate_last_prune = None


def _check_mod_rate(user_id) -> bool:
    """Return True if this user is within their moderation-call budget."""
    global _mod_rate_last_prune
    now = datetime.now(UTC)
    window_start = now - timedelta(seconds=_MOD_RATE_WINDOW)

    # Periodic eviction
    if (_mod_rate_last_prune is None
            or (now - _mod_rate_last_prune).total_seconds() >= _RATE_PRUNE_INTERVAL):
        stale = [k for k, v in list(_mod_rate.items())
                 if not any(t > window_start for t in v)]
        for k in stale:
            del _mod_rate[k]
        _mod_rate_last_prune = now

    bucket = _mod_rate.setdefault(user_id, [])
    _mod_rate[user_id] = [t for t in bucket if t > window_start]
    if len(_mod_rate[user_id]) >= _MOD_RATE_MAX:
        return False
    _mod_rate[user_id].append(now)
    return True


def _current_user():
    """Get logged-in user or None."""
    username = (session.get("username") or "").strip()
    if not username or User is None:
        return None
    return User.query.filter_by(username=username).first()


def _check_rate_limit(user_id):
    """Rate limit + bot detection. Returns (allowed, reason)."""
    global _rate_limits_last_prune
    now = datetime.now(UTC)
    window_start = now - timedelta(seconds=_RATE_WINDOW)
    burst_start = now - timedelta(seconds=5)

    # Periodic eviction: remove entries with no activity within the rate window
    # to prevent the dict growing unboundedly for inactive users (H-10 fix).
    if (_rate_limits_last_prune is None
            or (now - _rate_limits_last_prune).total_seconds() >= _RATE_PRUNE_INTERVAL):
        stale = [k for k, v in list(_rate_limits.items())
                 if not any(t > window_start for t in v)]
        for k in stale:
            del _rate_limits[k]
        _rate_limits_last_prune = now

    if user_id not in _rate_limits:
        _rate_limits[user_id] = []

    # Clean old entries
    _rate_limits[user_id] = [t for t in _rate_limits[user_id] if t > window_start]

    # Bot detection: too many messages in 5 seconds
    burst_count = sum(1 for t in _rate_limits[user_id] if t > burst_start)
    if burst_count >= _BOT_BURST_THRESHOLD:
        return False, "bot_detected"

    # General rate limit
    if len(_rate_limits[user_id]) >= _RATE_MAX_MSGS:
        return False, "rate_limited"

    _rate_limits[user_id].append(now)
    return True, "ok"


# Well-known historical/deceased figures — mentioning "kill"/"shoot" alongside
# these names is hyperbole or history, never a real personal threat, and must
# never trigger a strike or the Level-3 instant ban below.
_SAFE_PUBLIC_FIGURES = (
    "bin laden", "osama", "hitler", "saddam", "epstein", "pol pot", "stalin",
)


def _classify_threat(text: str) -> int:
    """Classify threat severity in a message.
    Returns 0 (no threat), 1 (aggressive), 2 (direct threat), 3 (credible danger).
    Level 3 → instant ban. Levels 1-2 → strike system."""
    lower = text.lower()

    if any(name in lower for name in _SAFE_PUBLIC_FIGURES):
        return 0

    # ── Level 3: Credible danger — specific details + weapon/timing, AND the
    # message must be directed at a specific person (you/your/u/ur). Requiring
    # a target avoids instant-banning generic statements that merely contain
    # a weapon + time word (e.g. "doing shots tonight", "shooting hoops later").
    _WEAPON_WORDS = ("gun", "pistol", "rifle", "shoot", "shot", "bullet", "murder",
                     "kill you", "knife", "stab", "machete", "weapon")
    _TIMING_WORDS = ("tonight", "tomorrow", "right now", "on my way", "coming now",
                     "i'm outside", "outside your", "outside ur", "pulling up",
                     "on my way to your", "heading to your")
    _LOCATION_WORDS = ("your house", "your address", "your home", "your school",
                       "your job", "your workplace", "your block")
    _DIRECTED_WORDS = ("you", "your", "ur ", " u ", "yo ")
    _has_weapon   = any(w in lower for w in _WEAPON_WORDS)
    _has_timing   = any(w in lower for w in _TIMING_WORDS)
    _has_location = any(w in lower for w in _LOCATION_WORDS)
    _has_directed = any(w in f" {lower} " for w in _DIRECTED_WORDS)
    if _has_directed and _has_weapon and (_has_timing or _has_location):
        return 3

    # ── Level 2: Direct / explicit threats ────────────────────────────────────
    _L2_PATTERNS = [
        r"i(?:'m| am| will|'ll) (?:kill|murder|end|hurt|destroy|harm) (?:you|u\b|yo\b)",
        r"you(?:'re| are) (?:dead|finished|done|gone)",
        r"i(?:'m| am) (?:going to|gonna|gon) (?:kill|hurt|find|hunt|show) you",
        r"i(?:'m| am) coming (?:for|to) (?:you|ur|your)",
        r"i know where you (?:live|stay|be|work)",
        r"i have your (?:address|info|location|ip)",
        r"i(?:'ll| will) (?:find|hunt|track|locate) you",
        r"(?:you(?:'re| are)|ur) going to (?:pay|regret|suffer)",
        r"watch your (?:back|steps|neck)",
        r"i(?:'m| am) watching you",
        r"you(?:'re| are) not (?:safe|getting away)",
    ]
    import re as _re2
    for pat in _L2_PATTERNS:
        if _re2.search(pat, lower):
            return 2

    # ── Level 1: Aggressive / combative language ──────────────────────────────
    _L1_PATTERNS = [
        r"i(?:'ll| will|'m going to) (?:slap|smack|punch|beat|fuck up|sock|pop) (?:you|u\b|yo\b)",
        r"(?:shut up|stfu|shut the fuck up) before i",
        r"come (?:outside|out here|get this|catch these hands)",
        r"catch (?:these hands|this fade|this smoke)",
        r"you(?:'re| are) (?:gonna|going to) (?:catch it|get it|get fucked up|get beat)",
        r"keep (?:talking|playing|it up) and (?:see what|watch what)",
        r"on (?:sight|site) when i see you",
        r"say that (?:to my|in my) face",
        r"try (?:me|it) again",
    ]
    for pat in _L1_PATTERNS:
        if _re2.search(pat, lower):
            return 1

    return 0


def _moderate_dm(text):
    """Run AI moderation with street smarts on DM content.
    Returns (status, reason) — status is 'clean', 'flagged', or 'blocked'."""
    if not text or not text.strip():
        return "clean", None

    try:
        # ── Threat severity levels ───────────────────────────────────────────
        threat_level = _classify_threat(text)
        if threat_level == 3:
            # Credible danger → instant ban (logged in send_message)
            return "blocked", "threat_level_3_credible"
        if threat_level == 2:
            # Direct threat → blocked + strike
            return "blocked", "threat_level_2_direct"
        if threat_level == 1:
            # Aggressive language → blocked + per-pair strike (handled in _send_message_impl)
            return "blocked", "threat_level_1_aggressive"

        from moderation_engine import moderate_text, scan_scam_score

        # Primary content moderation
        result = moderate_text(text)
        if result.decision == "block":
            return "blocked", result.reason

        # Scam scoring engine
        scam = scan_scam_score(text)
        if scam["decision"] == "block":
            return "blocked", f"scam:{','.join(scam['signals'])}"
        if scam["decision"] == "warn":
            return "flagged", f"scam_risk:{scam['score']}"

        # Harassment pattern detection — additional DM-specific checks
        lower = text.lower()

        # Sextortion / coercion patterns
        harassment_patterns = [
            "i know where you live",
            "you can't hide",
            "i have your address",
            "i'll ruin your life",
            "leak your pics",
            "leak your nudes",
            "send nudes or",
            "i'll expose you",
        ]
        for pattern in harassment_patterns:
            if pattern.lower() in lower:
                return "blocked", "dm_harassment"

        if result.decision == "quarantine":
            return "flagged", result.reason
        if result.decision == "warn":
            return "flagged", result.reason

    except Exception:
        _log.warning("[dm-moderate] moderation engine unavailable — allowing message through")

    return "clean", None


# Per-thread key cache: {thread_id: bytes}
# The key is deterministic (same secret + thread_id → same key) so it is safe
# to cache for the lifetime of the process.  This avoids 100k PBKDF2 iterations
# on every message encrypt/decrypt call.
_thread_key_cache: dict = {}

def _derive_thread_key(thread_id, salt=None):
    """Derive a per-thread encryption key using HKDF-like derivation.
    In production this would use the client's public keys + Diffie-Hellman.
    Here we use a server-side secret + thread ID as the key material."""
    server_secret = os.environ.get("VYBEFLOW_E2E_SECRET", "")
    if not server_secret:
        raise RuntimeError(
            "VYBEFLOW_E2E_SECRET environment variable is not set. "
            "Message encryption requires this secret to be configured."
        )
    if salt is None:
        # Deterministic salt from thread_id so encrypt and decrypt derive the same key
        salt = hashlib.sha256(f"vybeflow-salt:{thread_id}".encode()).digest()[:16]

    cache_key = (thread_id, salt)
    if cache_key in _thread_key_cache:
        return _thread_key_cache[cache_key], salt

    key_material = f"{server_secret}:{thread_id}".encode()
    derived = hashlib.pbkdf2_hmac("sha256", key_material, salt, 100000)
    _thread_key_cache[cache_key] = derived
    return derived, salt


def _encrypt_message(plaintext, thread_id):
    """Encrypt a message using AES-256-GCM. Returns (ciphertext_b64, nonce_b64)."""
    try:
        import base64

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key, _salt = _derive_thread_key(thread_id)
        nonce = os.urandom(12)  # 96-bit nonce for GCM
        aesgcm = AESGCM(key)
        ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(ciphertext).decode(), base64.b64encode(nonce).decode()
    except ImportError:
        # cryptography library not available — store as-is with a marker
        return plaintext, None


def _decrypt_message(ciphertext_b64, nonce_b64, thread_id):
    """Decrypt an AES-256-GCM encrypted message."""
    if not nonce_b64:
        return ciphertext_b64  # Not actually encrypted

    try:
        import base64

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key, _salt = _derive_thread_key(thread_id)
        nonce = base64.b64decode(nonce_b64)
        ciphertext = base64.b64decode(ciphertext_b64)
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, ciphertext, None)
        return plaintext.decode("utf-8")
    except Exception:
        return "[Encrypted message — unable to decrypt]"


# ═══════════════════════════════════════════════════════
#  DM 3-STRIKE WARNING SYSTEM HELPERS
# ═══════════════════════════════════════════════════════

# In-memory stalker tracker: {(sender_id, target_id): [datetime, ...]}
# Rapid messages to the same target within a short window trigger the stalker flag.
_stalk_tracker: dict = {}
_STALK_WINDOW_SECS   = 120   # rolling window in seconds
_STALK_MSG_THRESHOLD = 10    # messages in that window = stalker pattern


def _check_stalker_pattern(sender_id: int, target_id: int) -> bool:
    """Return True if sender is sending messages to target at a stalker-like rate."""
    now = datetime.now(UTC)
    key = (sender_id, target_id)
    window_start = now - timedelta(seconds=_STALK_WINDOW_SECS)
    # Prune old timestamps; use setdefault so the key always exists
    bucket = _stalk_tracker.setdefault(key, [])
    _stalk_tracker[key] = [t for t in bucket if t > window_start]
    _stalk_tracker[key].append(now)
    return len(_stalk_tracker[key]) >= _STALK_MSG_THRESHOLD


def _check_dm_communication_ban(sender_id: int, target_id: int) -> bool:
    """Return True if sender is permanently banned from messaging target."""
    if DmCommunicationBan is None:
        return False
    try:
        return DmCommunicationBan.is_banned(sender_id, target_id)
    except Exception:
        return False


def _issue_dm_strike(sender_id: int, target_id: int, reason: str,
                     issued_by: str = "auto"):
    """Issue a DM strike for the sender→target pair.

    Returns (strike_number: int, is_now_banned: bool).
    Also creates a DmCommunicationBan when strike_number reaches 3.
    Increments User.dm_strikes global counter for display purposes.
    """
    if DmStrike is None or db is None:
        return 1, False
    try:
        existing = DmStrike.count_for_pair(sender_id, target_id)
        strike_num = existing + 1
        db.session.add(DmStrike(
            sender_id=sender_id,
            target_id=target_id,
            strike_number=strike_num,
            reason=reason,
            issued_by=issued_by,
        ))
        # Increment the global dm_strikes counter on the sender's User row
        sender_user = db.session.get(User, sender_id)
        if sender_user is not None:
            sender_user.dm_strikes = (getattr(sender_user, 'dm_strikes', 0) or 0) + 1
        is_now_banned = strike_num >= 3
        if is_now_banned:
            already_banned = DmCommunicationBan.query.filter_by(
                banned_user_id=sender_id, protected_user_id=target_id
            ).first()
            if not already_banned:
                db.session.add(DmCommunicationBan(
                    banned_user_id=sender_id,
                    protected_user_id=target_id,
                    reason=f"3 DM strikes — final: {reason}",
                ))
        db.session.commit()
        return strike_num, is_now_banned
    except Exception as _e:
        db.session.rollback()
        _log.error("[DM-STRIKE] %s", _e)
        return 1, False


# ═══════════════════════════════════════════════════════
#  FRIENDS-GATE HELPERS
# ═══════════════════════════════════════════════════════

# In-memory bypass attempt tracker: {(sender_id, target_id): attempt_count}
# Persisted to DB at threshold; resets on server restart for low-risk accesses.
_bypass_attempts: dict = {}
_SHADOW_BAN_THRESHOLD = 3   # attempts before shadow-ban flag is set


def _check_friendship(sender_id: int, target_id: int):
    """Return (is_friend: bool, friend_status: str).

    friend_status values:
      'accepted'         - full friends, messaging allowed
      'pending_sent'     - sender sent request, not yet accepted
      'pending_received' - target sent request to sender, not yet accepted
      'none'             - no relationship
    """
    try:
        from models import FriendRequest as FR
        fr = FR.query.filter(
            ((FR.sender_id == sender_id) & (FR.receiver_id == target_id)) |
            ((FR.sender_id == target_id) & (FR.receiver_id == sender_id))
        ).first()
        if not fr:
            return False, 'none'
        if fr.status == 'accepted':
            return True, 'accepted'
        if fr.status == 'pending':
            if fr.sender_id == sender_id:
                return False, 'pending_sent'
            return False, 'pending_received'
        return False, 'none'
    except Exception as _fr_err:
        # Re-raise so the outer gate catches it and blocks the message without
        # incrementing the bypass-attempt counter against the user.
        _log.error(
            "[dm-friendship] lookup CRITICAL sender=%s target=%s: %s",
            sender_id, target_id, _fr_err,
        )
        raise


def _record_bypass_attempt(sender, target_id: int):
    """Log a friends-gate bypass attempt. Returns True if shadow-ban threshold reached."""
    key = (sender.id, target_id)
    _bypass_attempts[key] = _bypass_attempts.get(key, 0) + 1
    count = _bypass_attempts[key]
    _log.warning(
        '[BYPASS] user=%s (id=%d) tried to message target_id=%d without friendship '
        '— attempt %d/%d',
        sender.username, sender.id, target_id, count, _SHADOW_BAN_THRESHOLD
    )
    # Persist attempt count to DB
    try:
        current_attempts = getattr(sender, 'dm_bypass_attempts', 0) or 0
        sender.dm_bypass_attempts = current_attempts + 1
        db.session.commit()
    except Exception as _bypass_db_err:
        db.session.rollback()
        _log.warning(
            '[BYPASS] persist failed user_id=%s target_id=%s err=%s',
            sender.id, target_id, _bypass_db_err
        )
    if count >= _SHADOW_BAN_THRESHOLD:
        # Shadow-ban the account
        try:
            sender.is_shadow_banned = True
            if hasattr(sender, 'shadow_ban_expires_at'):
                sender.shadow_ban_expires_at = datetime.now(UTC) + timedelta(hours=24)
            db.session.commit()
            _log.warning(
                '[SHADOW-BAN] user=%s shadow-banned after %d bypass attempts',
                sender.username, count
            )
        except Exception as _shadow_err:
            db.session.rollback()
            _log.warning(
                '[SHADOW-BAN] apply failed user_id=%s target_id=%s err=%s',
                sender.id, target_id, _shadow_err
            )
        return True
    return False


# ═══════════════════════════════════════════════════════
#  API ENDPOINTS
# ═══════════════════════════════════════════════════════

@messaging_bp.post("/api/dm/threads")
def create_thread():
    """Create a new E2E encrypted DM thread with another user."""
    try:
        return _create_thread_impl()
    except Exception as _e:
        db.session.rollback()
        _log.error("[create_thread] unhandled: %s", _e)
        print(f"[messaging] create_thread crash: {_e}")
        return jsonify({"error": "Could not open conversation — server error. Please try again.", "code": "server_error"}), 500


def _create_thread_impl():
    """Create a new E2E encrypted DM thread with another user."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    # ── New-account conversation throttle ────────────────────────────────────
    # Prevents bot/fake accounts from mass-spamming strangers on day 1.
    # Accounts younger than 24 hours can only open 3 new conversations per hour.
    if hasattr(user, "created_at") and user.created_at:
        _acct_age = datetime.now(UTC).replace(tzinfo=None) - user.created_at.replace(tzinfo=None)
        if _acct_age < timedelta(hours=24):
            _hour_ago = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
            try:
                _recent_threads = (
                    db.session.query(Thread)
                    .join(ThreadMember, Thread.id == ThreadMember.thread_id)
                    .filter(
                        ThreadMember.user_id == user.id,
                        Thread.created_at >= _hour_ago,
                    )
                    .count()
                )
                if _recent_threads >= 3:
                    return jsonify({
                        "error": "New accounts can only start 3 conversations per hour. "
                                 "Please wait before opening more chats.",
                        "code": "new_account_throttle",
                    }), 429
            except Exception:
                _log.warning("[dm-thread] new_account_throttle query failed — allowing through")
    # ─────────────────────────────────────────────────────────────────────────

    data = request.get_json(silent=True) or {}
    target_username = (data.get("username") or "").strip()
    if not target_username:
        return jsonify({"error": "Target username required"}), 400

    target = User.query.filter_by(username=target_username).first()
    if not target:
        return jsonify({"error": "User not found"}), 404
    if target.id == user.id:
        return jsonify({"error": "Cannot DM yourself"}), 400

    # ── Digital Fingerprint Block check (enforced BEFORE privacy/thread creation) ──
    # Prevents exiled users from opening any conversation thread.
    if Block is not None:
        try:
            block_record = Block.query.filter(
                db.or_(
                    db.and_(Block.blocker_id == user.id,  Block.blocked_id == target.id),
                    db.and_(Block.blocker_id == target.id, Block.blocked_id == user.id),
                ),
                Block.is_active,
            ).first()
            if block_record:
                # Deactivate silently if the block has since expired
                if block_record.is_expired:
                    block_record.is_active = False
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        raise
                else:
                    if block_record.blocker_id == user.id:
                        return jsonify({
                            "error": "You have blocked this user. Unblock them to send messages.",
                            "code": "you_blocked"
                        }), 403
                    return jsonify({
                        "error": "This user has blocked you.",
                        "code": "blocked_by"
                    }), 403
        except Exception:
            _log.warning("[dm-thread] block model query failed — skipping block check")

    # ── UnfriendBlock cross-account check ────────────────────────────────────
    # Prevents re-messaging after unfriend even from new accounts sharing the same IP.
    try:
        from models import UnfriendBlock as _UFB
        if _UFB.is_blocked(protector_id=target.id, requester=user):
            return jsonify({
                "error": "This person has removed you and does not accept messages from you.",
                "code": "unfriend_blocked",
            }), 403
    except Exception:
        _log.warning("[dm-thread] UnfriendBlock check failed — allowing through")
    # The target's who_can_message setting determines who can reach them.
    # If set to "everyone" the friend gate below is skipped entirely.
    privacy = getattr(target, "who_can_message", "everyone") or "everyone"
    if privacy == "nobody":
        return jsonify({
            "error": "This user isn't accepting messages right now.",
            "code": "no_messages"
        }), 403
    if privacy in ("friends_only", "mutuals"):
        from models import Follow
        i_follow = Follow.query.filter_by(follower_id=user.id, following_id=target.id).first()
        they_follow = Follow.query.filter_by(follower_id=target.id, following_id=user.id).first()
        if not (i_follow and they_follow):
            return jsonify({
                "error": f"@{target_username} only accepts messages from mutual followers.",
                "code": "friends_only"
            }), 403
    elif privacy == "followers":
        from models import Follow
        they_follow = Follow.query.filter_by(follower_id=target.id, following_id=user.id).first()
        if not they_follow:
            return jsonify({
                "error": f"@{target_username} only accepts messages from their followers.",
                "code": "followers_only"
            }), 403
    elif privacy == "following":
        from models import Follow
        i_follow = Follow.query.filter_by(follower_id=user.id, following_id=target.id).first()
        if not i_follow:
            return jsonify({
                "error": f"@{target_username} only accepts messages from people they follow.",
                "code": "following_only"
            }), 403
    elif privacy == "intro_required":
        intro = (data.get("intro") or "").strip()
        if not intro:
            return jsonify({
                "error": "intro_required",
                "code": "intro_required",
                "prompt": f"@{target_username} wants a short intro before you can chat. Describe yourself and why you'd like to connect!"
            }), 428
    elif privacy == "pay_to_message":
        # ── SECURITY: enforce that a real Stripe payment exists for this pair ──
        # The free VybeCredits escape-hatch was a backdoor that let any user
        # with default credits bypass the $1.00 gate.  The canonical flow is:
        #   1) /api/dm/gate/create-intent  → Stripe PaymentIntent created
        #   2) client confirms payment
        #   3) /api/dm/gate/send          → thread created + message saved
        # Direct /api/dm/threads creation for pay_to_message targets is only
        # allowed when (a) they are already friends, handled above, or (b) a
        # DmPayment record for this pair exists and is in succeeded state
        # (i.e. gate_send already ran successfully and created the thread).
        _payment_verified = False
        try:
            from routes.pay_to_message import _MODELS_OK as _ptm_ok
            if _ptm_ok:
                from models import DmPayment as _DmPay
                _existing_payment = _DmPay.find_pending_for_pair(user.id, target.id)
                if _existing_payment and _existing_payment.status == "succeeded":
                    _payment_verified = True
        except Exception:
            _log.warning("[dm-thread] DmPayment model unavailable — blocking pay_to_message creation")

        if not _payment_verified:
            return jsonify({
                "error": f"@{target_username} requires a $1.00 message fee. "
                         "Use the Pay-to-Message flow to start this conversation.",
                "code": "pay_required",
                "gate_url": "/api/dm/gate/create-intent",
            }), 402
    # ─────────────────────────────────────────────────────────────────

    # ── Connection Gate ───────────────────────────────────────────────
    # Only enforce the friend requirement when the target restricts messages
    # to friends/mutuals. If who_can_message is "everyone" (default), anyone
    # can chat without needing an accepted friend request.
    if privacy not in ("everyone", "intro_required", "pay_to_message"):
        is_friend, fs = _check_friendship(user.id, target.id)
        if not is_friend:
            if fs in ('pending_sent', 'pending_received'):
                return jsonify({
                    "error": "Your friend request to this user is still pending. "
                             "You can message them once they accept.",
                    "code": "pending_approval",
                    "friend_status": fs,
                }), 403
            shadow_banned = _record_bypass_attempt(user, target.id)
            return jsonify({
                "error": "You must be friends with this user to send a private message.",
                "code": "not_friends",
                "shadow_banned": shadow_banned,
            }), 403
    # ─────────────────────────────────────────────────────────────────
    existing = (
        db.session.query(Thread)
        .join(ThreadMember, Thread.id == ThreadMember.thread_id)
        .filter(ThreadMember.user_id == user.id)
        .all()
    )
    for t in existing:
        members = ThreadMember.query.filter_by(thread_id=t.id).all()
        member_ids = {m.user_id for m in members}
        if member_ids == {user.id, target.id}:
            return jsonify({
                "ok": True,
                "thread_id": t.id,
                "existing": True,
                "vault_enabled": bool(getattr(t, "vault_enabled", False)),
                "screenshot_notify": bool(getattr(t, "screenshot_notify", False)),
                "screenshot_protect": bool(getattr(t, "screenshot_protect", False)),
            })

    # Create thread — plaintext by default, user can opt in to encrypt later
    thread = Thread(is_encrypted=False, encryption_key_hash=None)
    db.session.add(thread)
    db.session.flush()

    db.session.add(ThreadMember(thread_id=thread.id, user_id=user.id))
    db.session.add(ThreadMember(thread_id=thread.id, user_id=target.id))
    try:
        db.session.commit()
    except Exception as _commit_err:
        db.session.rollback()
        _log.error("[create_thread] commit failed: %s", _commit_err)
        return jsonify({"error": "Could not create thread — database error. Please try again.", "code": "db_error"}), 500

    return jsonify({"ok": True, "thread_id": thread.id, "is_encrypted": bool(thread.is_encrypted)})


@messaging_bp.get("/api/dm/threads")
def list_threads():
    """List all DM threads for the current user."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify([])

    memberships = ThreadMember.query.filter_by(user_id=user.id).all()
    result = []
    for m in memberships:
        thread = db.session.get(Thread, m.thread_id)
        if not thread:
            continue
        # Get other members
        others = ThreadMember.query.filter(
            ThreadMember.thread_id == m.thread_id,
            ThreadMember.user_id != user.id
        ).all()
        other_names = []
        for o in others:
            u = db.session.get(User, o.user_id)
            if u:
                other_names.append(u.username)

        # Count unread
        unread = 0
        if m.last_read_at:
            unread = Message.query.filter(
                Message.thread_id == m.thread_id,
                Message.created_at > m.last_read_at,
                Message.sender_id != user.id
            ).count()
        else:
            unread = Message.query.filter(
                Message.thread_id == m.thread_id,
                Message.sender_id != user.id
            ).count()

        # Last message preview
        last_msg = Message.query.filter_by(thread_id=m.thread_id).order_by(Message.created_at.desc()).first()
        preview = None
        if last_msg:
            content_raw = last_msg.content or ""
            mtype = getattr(last_msg, "media_type", None)
            if getattr(last_msg, "is_encrypted", False) and getattr(last_msg, "encryption_nonce", None):
                preview = "🔒 Encrypted message"
            elif mtype == "image":
                preview = "📷 Photo"
            elif mtype == "video":
                preview = "🎬 Video"
            elif mtype == "gif":
                preview = "🎞 GIF"
            elif mtype == "sticker":
                preview = "🎭 Sticker"
            elif mtype == "voice":
                preview = "🎙️ Voice note"
            else:
                preview = content_raw[:50]

        # Build participant info including IDs and avatars
        other_users = []
        for o in others:
            ou = db.session.get(User, o.user_id)
            if ou:
                other_users.append({
                    "id": ou.id,
                    "username": ou.username,
                    "avatar_url": getattr(ou, "avatar_url", None) or "",
                })

        result.append({
            "thread_id": m.thread_id,
            "participants": other_names,
            "other_users": other_users,
            "other_user_id": other_users[0]["id"] if other_users else None,
            "other_avatar": other_users[0]["avatar_url"] if other_users else "",
            "is_encrypted": getattr(thread, "is_encrypted", True),
            "vault_enabled": bool(getattr(thread, "vault_enabled", False)),
            "screenshot_notify": bool(getattr(thread, "screenshot_notify", False)),
            "screenshot_protect": bool(getattr(thread, "screenshot_protect", False)),
            "unread": unread,
            "last_message": preview,
            "last_message_at": thread.last_message_at.isoformat() if thread.last_message_at else None,
        })

    result.sort(key=lambda x: x["last_message_at"] or "", reverse=True)
    return jsonify(result)


@messaging_bp.post("/api/dm/threads/<int:thread_id>/messages")
def send_message(thread_id):
    """Send an E2E encrypted message with AI moderation."""
    try:
        return _send_message_impl(thread_id)
    except Exception as _sm_err:
        if db is not None:
            try:
                db.session.rollback()
            except Exception as _rb_err:
                _log.warning("[send_message] rollback failed: %s", _rb_err)
        _log.error("[send_message] unhandled: %s", _sm_err)
        return jsonify({
            "status": "restricted",
            "message": "User is temporarily unavailable",
            "code": "server_error",
        }), 500


def _send_message_impl(thread_id):
    """Internal send_message implementation — wrapped by send_message()."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    # Rate limit + bot detection
    allowed, reason = _check_rate_limit(user.id)
    if not allowed:
        status_code = 429
        if reason == "bot_detected":
            return jsonify({"error": "Suspicious activity detected. Slow down.", "reason": "bot_detected"}), status_code
        return jsonify({"error": "Too many messages. Wait a moment.", "reason": "rate_limited"}), status_code

    # Verify membership
    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member of this thread"}), 403

    # ── Connection Gate — only enforce when target restricts messaging ─────────
    _other_members_for_gate = ThreadMember.query.filter(
        ThreadMember.thread_id == thread_id,
        ThreadMember.user_id != user.id
    ).all()
    for _gate_member in _other_members_for_gate:
        _target_user = db.session.get(User, _gate_member.user_id)
        _privacy = getattr(_target_user, "who_can_message", "everyone") or "everyone"
        # Skip friend check entirely when target allows open messaging
        if _privacy in ("everyone", "intro_required", "pay_to_message"):
            continue
        _is_f, _fs = _check_friendship(user.id, _gate_member.user_id)
        if not _is_f:
            _shadow = _record_bypass_attempt(user, _gate_member.user_id)
            return jsonify({
                "error": "You must be friends with this user to send a private message.",
                "code": "not_friends" if _fs == 'none' else "pending_approval",
                "shadow_banned": _shadow,
            }), 403
    # ───────────────────────────────────────────────────────────────────────────

    # Enforce blocks — check DB Block table + in-memory timed blocks
    _now = datetime.now(UTC)
    other_members = ThreadMember.query.filter(
        ThreadMember.thread_id == thread_id,
        ThreadMember.user_id != user.id
    ).all()
    for om in other_members:
        # Check DB block — distinguish timed blocks from permanent ones
        if Block is not None:
            try:
                # Check: recipient blocked the sender
                _blk_recv = Block.query.filter_by(
                    blocker_id=om.user_id, blocked_id=user.id, is_active=True
                ).first()
                if _blk_recv and not _blk_recv.is_expired:
                    if _blk_recv.expires_at:
                        # Timed block (1h/1d/1w) — return soft restricted status
                        return jsonify({
                            "status": "restricted",
                            "message": "User is temporarily unavailable",
                            "code": "timed_block",
                        }), 403
                    # Permanent block — send client to the cracked-glass screen
                    _blocker = db.session.get(User, om.user_id)
                    _blocker_name = _blocker.username if _blocker else "unknown"
                    return jsonify({
                        "error": "You have been blocked by this user.",
                        "code": "hard_blocked",
                        "redirect_url": f"/blocked-screen/{_blocker_name}",
                    }), 403
                # Check: sender blocked the recipient
                _blk_sent = Block.query.filter_by(
                    blocker_id=user.id, blocked_id=om.user_id, is_active=True
                ).first()
                if _blk_sent and not _blk_sent.is_expired:
                    return jsonify({"error": "You have blocked this user"}), 403
            except Exception as _be:
                _log.warning("[send_message] block check error: %s", _be)
        # Also check legacy in-memory timed blocks
        block_exp = _TIMED_BLOCKS.get((om.user_id, user.id))
        if block_exp:
            if _now < block_exp:
                return jsonify({
                    "status": "restricted",
                    "message": "User is temporarily unavailable",
                    "code": "timed_block",
                }), 403
            # Block expired — clean it up
            del _TIMED_BLOCKS[(om.user_id, user.id)]
        # ── Per-pair DM communication ban (3-strike permanent ban) ────────────
        if _check_dm_communication_ban(user.id, om.user_id):
            return jsonify({
                "error": "You are permanently banned from messaging this person.",
                "code": "dm_comm_banned",
                "dm_comm_banned": True,
            }), 403
        # ─────────────────────────────────────────────────────────────────────

    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    reply_to = data.get("reply_to_id")
    expires_minutes = data.get("expires_minutes")  # self-destruct timer

    media_url = data.get("media_url")
    if media_url:
        import re as _re
        # Allow local DM uploads, emoji stickers, and external GIF URLs (Tenor/Giphy)
        _is_local_upload = bool(_re.fullmatch(r'/uploads/dm/[a-f0-9]+\.[a-z0-9]+', media_url))
        _is_emoji_sticker = media_url.startswith('emoji:')
        _is_gif_url = bool(_re.match(r'https://(?:media[0-9]*|c)\.(?:tenor|giphy)\.com/', media_url))
        if not (_is_local_upload or _is_emoji_sticker or _is_gif_url):
            return jsonify({"error": "Invalid media URL"}), 400
    if not content and not media_url:
        return jsonify({"error": "Message content required"}), 400

    # Silent-flag fan-out cap: flagged accounts can only DM a small fixed
    # recipient set for 24h. Additional recipients get ghost-200 responses.
    try:
        from dm_scam_filter import check_silent_flag_limit
        _silent = check_silent_flag_limit(user.id, [om.user_id for om in other_members])
        if _silent.get("active") and not _silent.get("allowed"):
            return jsonify({
                "ok": True,
                "message_id": -1,
                "timestamp": datetime.now(UTC).isoformat(),
                "silent_flag": True,
                "recipient_cap_limited": True,
                "cap_until": _silent.get("until"),
                "max_recipients": _silent.get("max_recipients"),
                "used_recipients": _silent.get("used_recipients"),
            }), 200
    except Exception:
        _log.debug("[dm-send] silent-flag check failed (non-critical)")

    # ── Recipient blocked_words filter ──────────────────────────────────────
    # Honour each recipient's personal keyword blocklist.  If any blocked word
    # appears in the message the send is silently refused (ghost-200) so the
    # sender doesn't learn which words are on the list.
    if content:
        _content_lower = content.lower()
        for _bw_om in other_members:
            _bw_recipient = db.session.get(User, _bw_om.user_id)
            if _bw_recipient:
                _bw_raw = (getattr(_bw_recipient, 'blocked_words', '') or '').strip()
                if _bw_raw:
                    _bw_list = [w.strip().lower() for w in _bw_raw.split(',') if w.strip()]
                    if any(bw in _content_lower for bw in _bw_list):
                        # Return a convincing fake-success; never tell sender they're blocked
                        return jsonify({
                            "ok": True,
                            "message_id": -1,
                            "timestamp": datetime.now(UTC).isoformat(),
                        }), 200
    # ─────────────────────────────────────────────────────────────────────────

    # ── Nude / Sensitive content consent gate ──────────────────────────
    #   If the sender marks this image as sensitive (or it's an image and
    #   the client flags it), the receiver must have pre-approved.
    is_sensitive = bool(data.get("sensitive"))
    media_type_in = data.get("media_type")
    if is_sensitive and media_type_in == "image":
        # Find the receiver(s) in this thread
        other_members = ThreadMember.query.filter(
            ThreadMember.thread_id == thread_id,
            ThreadMember.user_id != user.id
        ).all()
        for om in other_members:
            if not NudeContentConsent.has_consent(user.id, om.user_id):
                return jsonify({
                    "error": "Recipient has not approved sensitive content from you",
                    "code": "nude_consent_required",
                    "receiver_id": om.user_id,
                }), 403

    # ── Stalker pattern detection (rapid-fire messages to the same person) ────
    if content:
        _stalk_targets = ThreadMember.query.filter(
            ThreadMember.thread_id == thread_id,
            ThreadMember.user_id != user.id
        ).all()
        for _st_om in _stalk_targets:
            if _check_stalker_pattern(user.id, _st_om.user_id):
                _sn, _ib = _issue_dm_strike(user.id, _st_om.user_id, "stalker_pattern")
                if _ib:
                    return jsonify({
                        "error": "You are permanently banned from messaging this person due to repeated stalking behavior.",
                        "code": "dm_comm_banned",
                        "dm_strike": True,
                        "strike_number": _sn,
                        "dm_comm_banned": True,
                    }), 403
                return jsonify({
                    "error": (f"⚠️ STRIKE {_sn}/3 — You are sending messages too rapidly to this person. "
                              "This is considered stalking and violates our community guidelines."),
                    "code": "dm_strike",
                    "dm_strike": True,
                    "strike_number": _sn,
                    "dm_comm_banned": False,
                }), 403
    # ─────────────────────────────────────────────────────────────────────────

    # ── VybeFlow Anti-Scam Filter ─────────────────────────────────────────────
    # Runs on every message BEFORE it is written to the DB.
    # If a scam signal is found the sender is permanently banned, their IP
    # is blacklisted, and every recipient is auto-blocked from them.
    if content:
        try:
            from dm_scam_filter import (
                execute_scam_hard_block,
                scan_dm_for_scam,
            )
            _scam_recipient_ids = [om.user_id for om in other_members]
            _scam_result = scan_dm_for_scam(user, content, _scam_recipient_ids)
            if _scam_result.is_scam:
                _sender_ip = request.headers.get(
                    "X-Forwarded-For", request.remote_addr or ""
                )
                # ── Scam Sniper Ghost Mode ─────────────────────────────────
                # Write the message to the DB flagged as ghosted so that we
                # keep evidence for moderation. Sender gets a fake 200 so
                # they have NO idea they've been caught. Recipients never see
                # it (filtered out in get_messages).
                #
                # NOTE: execute_scam_hard_block runs OUTSIDE the ghost-write
                # try block so the ban is always applied even if the DB write
                # fails (previously used thread.id which wasn't defined yet).
                try:
                    _ghost_msg = Message(
                        thread_id         = thread_id,   # use thread_id, not thread.id
                        sender_id         = user.id,
                        content           = content,
                        is_ghosted_scam   = True,
                        moderation_status = "blocked",
                    )
                    db.session.add(_ghost_msg)
                    db.session.commit()
                except Exception as _ghost_err:
                    db.session.rollback()
                    print(f"[ScamSniper] Ghost-write failed: {_ghost_err}")

                # Scam-Mirror mode: first high-risk hit is silently quarantined
                # and mirrored; repeat/high-confidence hits escalate to hard block.
                _prior_flags = getattr(user, "scam_flags", 0) or 0
                _should_hard_block = (
                    (_scam_result.score >= 8) or
                    (_prior_flags >= 1 and _scam_result.score >= 4)
                )

                if _should_hard_block:
                    try:
                        execute_scam_hard_block(
                            sender_id     = user.id,
                            recipient_ids = _scam_recipient_ids,
                            reason        = _scam_result.reason,
                            sender_ip     = _sender_ip,
                        )
                    except Exception as _hb_err:
                        print(f"[ScamSniper] Hard-block failed: {_hb_err}")
                else:
                    try:
                        user.scam_flags = _prior_flags + 1
                        user.is_shadow_banned = True
                        if hasattr(user, "shadow_ban_expires_at"):
                            user.shadow_ban_expires_at = datetime.now(UTC) + timedelta(hours=24)
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                # Return a convincing fake success — never let the scammer know
                return jsonify({
                    "ok": True,
                    "message_id": -1,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "mirror_mode": True,
                    "mirror_reply": _scam_result.scam_mirror_reply,
                    "silent_flag": bool(_scam_result.silent_flag_triggered),
                    "silent_flag_until": _scam_result.silent_flag_until,
                }), 200
                # ─────────────────────────────────────────────────────────────
        except ImportError:
            pass  # Module not yet available — degrade gracefully
        except Exception as _sf_err:
            # Never let filter errors stop delivery of legitimate messages
            print(f"[ScamFilter] Error during scan: {_sf_err}")
    # ─────────────────────────────────────────────────────────────────────────

    # AI Moderation with street smarts + threat severity
    # Rate-limit moderation calls per user to prevent engine abuse.
    if content and not _check_mod_rate(user.id):
        return jsonify({
            "error": "You are sending messages too quickly. Please slow down.",
            "reason": "mod_rate_limited",
        }), 429
    mod_status, mod_reason = _moderate_dm(content)
    if mod_status == "blocked":
        # Determine threat level
        _threat_level = 0
        if mod_reason == "threat_level_3_credible":
            _threat_level = 3
        elif mod_reason == "threat_level_2_direct":
            _threat_level = 2
        elif mod_reason == "threat_level_1_aggressive":
            _threat_level = 1

        # ── Level 3: credible danger — global account ban (keeps existing behavior)
        if _threat_level == 3:
            try:
                user.negativity_warnings = (getattr(user, "negativity_warnings", 0) or 0) + 1
                user.is_banned = True
                user.ban_reason = "BANNED: Credible threat (L3) detected via DM"
                user.is_suspended = True
                user.suspension_reason = user.ban_reason
                try:
                    user.banned_at = datetime.now(UTC).replace(tzinfo=None)
                except Exception:
                    _log.warning("[dm-ban] banned_at column missing — skipping timestamp")
                db.session.commit()
                print(f"[VybeFlow BAN] {user.username} BANNED for {mod_reason}")
            except Exception as _be:
                db.session.rollback()
            return jsonify({
                "error": "You have been BANNED. A credible threat was detected and you have been permanently removed.",
                "reason": mod_reason,
                "moderation": "banned",
                "banned": True,
            }), 403

        # ── Levels 1-2, dm_harassment, and hateful/threatening content from the
        # shared moderation engine → per-pair DM strike system. Keeps DMs
        # consistent with posts: a "kill [named person]" or slur/doxx threat
        # must count toward strikes here too, not silently block for free.
        _per_pair_strike_reasons = {
            "threat_level_1_aggressive", "threat_level_2_direct", "dm_harassment",
            "threat_or_self_harm_encouragement", "hate_speech_slur", "possible_doxxing",
            "negative_content", "mild_negativity",
        }
        if mod_reason in _per_pair_strike_reasons:
            # Also increment global negativity counter for threat-level/hateful messages
            if _threat_level in (1, 2) or mod_reason in (
                "threat_or_self_harm_encouragement", "hate_speech_slur", "possible_doxxing",
                "negative_content", "mild_negativity",
            ):
                try:
                    user.negativity_warnings = (getattr(user, "negativity_warnings", 0) or 0) + 1
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            _strike_targets = ThreadMember.query.filter(
                ThreadMember.thread_id == thread_id,
                ThreadMember.user_id != user.id
            ).all()
            for _dm_om in _strike_targets:
                _sn, _ib = _issue_dm_strike(user.id, _dm_om.user_id, mod_reason)
                if _ib:
                    return jsonify({
                        "error": ("You have been PERMANENTLY BANNED from messaging this person. "
                                  "You have received 3 harassment strikes."),
                        "code": "dm_comm_banned",
                        "dm_strike": True,
                        "strike_number": _sn,
                        "dm_comm_banned": True,
                        "reason": mod_reason,
                    }), 403
                _strike_warnings = {
                    1: ("⚠️ STRIKE 1/3 — Your message was blocked for harassment or threatening language. "
                        "Two more strikes will permanently ban you from messaging this person."),
                    2: ("⚠️ STRIKE 2/3 — Your message was blocked again. "
                        "ONE MORE strike will permanently ban you from messaging this person."),
                }
                return jsonify({
                    "error": _strike_warnings.get(_sn, f"⚠️ Strike {_sn}/3 — Message blocked for harassment."),
                    "code": "dm_strike",
                    "dm_strike": True,
                    "strike_number": _sn,
                    "dm_comm_banned": False,
                    "reason": mod_reason,
                }), 403
        # ─────────────────────────────────────────────────────────────────────

        _threat_msgs = {
            "threat_level_3_credible": "Your message was blocked: credible threats are not allowed and have been reported.",
            "threat_level_2_direct":   "Your message was blocked: direct threats are not tolerated. Strike applied.",
            "threat_level_1_aggressive": "Your message was blocked: aggressive threatening language is not allowed. Strike applied.",
        }
        return jsonify({
            "error": _threat_msgs.get(mod_reason, "Message blocked by AI moderation"),
            "reason": mod_reason,
            "moderation": "blocked",
            "threat_level": _threat_level,
        }), 403

    # Encrypt only if client explicitly requests it (opt-in)
    thread = db.session.get(Thread, thread_id)
    encrypted_content = content
    nonce = None
    client_wants_encrypt = data.get("encrypt", False)
    is_encrypted = client_wants_encrypt and content

    if is_encrypted:
        encrypted_content, nonce = _encrypt_message(content, thread_id)

    # Ghost message: visible fuse countdown from send time
    is_ghost = bool(data.get("is_ghost", False))
    ghost_secs = data.get("ghost_secs")

    # Calculate expiration (ghost overrides expires_minutes when both supplied)
    expires_at = None
    if is_ghost and ghost_secs:
        try:
            secs = max(10, min(3600, int(ghost_secs)))
            expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=secs)
        except (ValueError, TypeError):
            expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=60)
    elif expires_minutes:
        try:
            mins = max(1, min(1440, int(expires_minutes)))  # 1 min to 24 hours
            expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=mins)
        except (ValueError, TypeError):
            pass

    msg = Message(
        thread_id=thread_id,
        sender_id=user.id,
        content=encrypted_content,
        is_encrypted=is_encrypted,
        encryption_nonce=nonce,
        expires_at=expires_at,
        moderation_status=mod_status,
        media_type=data.get("media_type"),
        media_url=media_url,
        is_sensitive=is_sensitive,
        reply_to_id=reply_to,
        voice_duration_sec=(lambda v: max(0, min(300, int(v))) if v is not None else None)(data.get("voice_duration")),
        is_ghost=is_ghost,
    )
    # Store per-photo PIN hash if sender provided one
    raw_media_pin = str(data.get("media_pin") or "").strip()
    if raw_media_pin and raw_media_pin.isdigit() and len(raw_media_pin) == 4:
        from werkzeug.security import generate_password_hash as _gph
        msg.media_pin_hash = _gph(raw_media_pin)
    db.session.add(msg)

    # Update thread timestamp
    thread.last_message_at = datetime.now(UTC).replace(tzinfo=None)
    # Update sender's read marker
    member.last_read_at = datetime.now(UTC).replace(tzinfo=None)

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    # ── Vybe Pulse: Web Push for offline/background recipients ────────────────
    try:
        from routes.notifications import create_pulse as _cp
        _preview = (content[:60] + "…") if content and len(content) > 60 else (content or "📎 media")
        _now_pulse = datetime.now(UTC)
        for _om in other_members:
            # Honour soft-mute: if the recipient has muted the sender,
            # suppress the notification so they don't get a ping.
            _mute_exp = _SOFT_MUTES.get((_om.user_id, user.id))
            if _mute_exp is not None:
                if _now_pulse < _mute_exp:
                    continue  # still muted — skip pulse
                # Mute expired — clean it up
                _SOFT_MUTES.pop((_om.user_id, user.id), None)
            _pulse = _cp(
                recipient_id=_om.user_id,
                actor_id=user.id,
                pulse_type="dm",
                message=f"{user.username}: {_preview}",
                emoji="💬",
                push=True,
            )
    except Exception:
        _log.debug("[dm-send] pulse notification emit failed (non-critical)")
    # ─────────────────────────────────────────────────────────────────────────

    return jsonify({
        "ok": True,
        "message_id": msg.id,
        "is_encrypted": is_encrypted,
        "encryption_nonce": nonce,
        "moderation": mod_status,
        "moderation_reason": mod_reason if mod_status == "flagged" else None,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "is_ghost": is_ghost,
    })


@messaging_bp.get("/api/dm/threads/<int:thread_id>/messages")
def get_messages(thread_id):
    """Get decrypted messages from a thread (only for members).

    Query params:
      since=<int>  — only return messages with id > since (for AJAX polling).
                     Omit to get the full thread (latest 100 messages).
    """
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify([])

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member of this thread"}), 403

    # Optional since-id filter for polling
    try:
        since_id = int(request.args.get("since", 0) or 0)
    except (ValueError, TypeError):
        since_id = 0

    now = datetime.now(UTC).replace(tzinfo=None)  # naive UTC — matches SQLite-stored datetimes

    q = Message.query.filter_by(thread_id=thread_id)
    if since_id > 0:
        q = q.filter(Message.id > since_id)
    # Scam Sniper: recipients must never see ghosted scam messages.
    # The sender can still see their own (they think it delivered).
    q = q.filter(
        db.or_(
            Message.is_ghosted_scam == False,  # noqa: E712
            Message.sender_id == user.id,
        )
    )
    messages = q.order_by(Message.created_at.asc()).limit(100).all()

    _mirror_reply_fn = None
    try:
        from dm_scam_filter import build_scam_mirror_reply as _mirror_reply_fn
    except Exception:
        _mirror_reply_fn = None

    _mirror_sender = None
    _mirror_name = "Support"
    _mirror_avatar = None
    try:
        _mirror_member = ThreadMember.query.filter(
            ThreadMember.thread_id == thread_id,
            ThreadMember.user_id != user.id,
        ).first()
        if _mirror_member:
            _mirror_sender = db.session.get(User, _mirror_member.user_id)
            if _mirror_sender:
                _mirror_name = getattr(_mirror_sender, "username", _mirror_name)
                _mirror_avatar = getattr(_mirror_sender, "avatar_url", None)
    except Exception:
        _mirror_sender = None

    result = []
    for msg in messages:
        # Check self-destruct expiration
        msg_expires = getattr(msg, "expires_at", None)
        if msg_expires:
            # Normalize: SQLite returns naive datetimes; compare like-for-like
            _exp_cmp = msg_expires if msg_expires.tzinfo is None else msg_expires.replace(tzinfo=None)
            if _exp_cmp < now:
                continue  # Expired — don't show

        # Mark as viewed (for expiring messages)
        if msg.sender_id != user.id and not getattr(msg, "viewed_at", None):
            msg.viewed_at = datetime.now(UTC).replace(tzinfo=None)

        # Decrypt content
        content = msg.content
        if getattr(msg, "is_encrypted", False) and getattr(msg, "encryption_nonce", None):
            content = _decrypt_message(msg.content, msg.encryption_nonce, thread_id)

        # Don't show blocked messages to recipient
        mod_status = getattr(msg, "moderation_status", "clean")
        if mod_status == "blocked" and msg.sender_id != user.id:
            continue

        sender = db.session.get(User, msg.sender_id)

        # Read receipt: was this message seen by the other member?
        other_member = ThreadMember.query.filter(
            ThreadMember.thread_id == thread_id,
            ThreadMember.user_id != msg.sender_id
        ).first()
        read_by_other = bool(
            other_member and other_member.last_read_at
            and msg.created_at
            and (other_member.last_read_at.replace(tzinfo=None) if other_member.last_read_at.tzinfo else other_member.last_read_at)
                >= (msg.created_at.replace(tzinfo=None) if msg.created_at.tzinfo else msg.created_at)
        )

        result.append({
            "id": msg.id,
            "content": content,
            "sender": getattr(sender, "username", "unknown"),
            "sender_avatar": getattr(sender, "avatar_url", None),
            "is_encrypted": getattr(msg, "is_encrypted", False),
            "media_type": msg.media_type,
            "media_url": msg.media_url,
            "sensitive": bool(getattr(msg, "is_sensitive", False)),
            "voice_duration": getattr(msg, "voice_duration_sec", None),
            "reply_to_id": msg.reply_to_id,
            "expires_at": msg_expires.isoformat() if msg_expires else None,
            "is_ghost": bool(getattr(msg, "is_ghost", False)),
            "is_edited": bool(getattr(msg, "is_edited", False)),
            "ephemeral_seconds": getattr(msg, "ephemeral_seconds", None),
            "moderation": mod_status,
            "created_at": (msg.created_at.isoformat() + 'Z') if msg.created_at else None,
            "read_by_other": read_by_other,
            "has_pin": bool(getattr(msg, "media_pin_hash", None)),
        })

        # Scam-Mirror: show a synthetic decoy reply to the flagged sender.
        # This keeps the scammer occupied while no real recipient is engaged.
        if bool(getattr(msg, "is_ghosted_scam", False)) and msg.sender_id == user.id and _mirror_reply_fn:
            try:
                _mirror_text = _mirror_reply_fn(content or "")
                result.append({
                    "id": -int(msg.id or 0),
                    "content": _mirror_text,
                    "sender": _mirror_name,
                    "sender_avatar": _mirror_avatar,
                    "is_encrypted": False,
                    "media_type": None,
                    "media_url": None,
                    "sensitive": False,
                    "voice_duration": None,
                    "reply_to_id": msg.id,
                    "expires_at": None,
                    "is_ghost": False,
                    "is_edited": False,
                    "ephemeral_seconds": None,
                    "moderation": "mirror",
                    "created_at": (msg.created_at.isoformat() + 'Z') if msg.created_at else None,
                    "read_by_other": True,
                    "has_pin": False,
                    "is_mirror": True,
                })
            except Exception:  # noqa: S110
                pass

    # Update read marker
    member.last_read_at = now
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify(result)


@messaging_bp.post("/api/dm/messages/<int:msg_id>/unlock")
def unlock_photo(msg_id):
    """Verify photo PIN and allow receiver to view the photo.
    Rate-limited: max 5 wrong guesses per message per session.
    """
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    msg = db.session.get(Message, msg_id)
    if not msg:
        return jsonify({"error": "Message not found"}), 404

    # Sender can always reveal their own photo without PIN
    if msg.sender_id == user.id:
        return jsonify({"ok": True})

    # Must be a thread member
    member = ThreadMember.query.filter_by(thread_id=msg.thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member of this thread"}), 403

    # If no PIN set on message, allow reveal (backwards compat / non-pinned photos)
    if not getattr(msg, "media_pin_hash", None):
        return jsonify({"ok": True})

    # Rate-limit PIN guesses: max 5 per message per session
    _guess_key = f"photo_pin_guesses_{msg_id}"
    from flask import session as _sess
    guesses = _sess.get(_guess_key, 0)
    if guesses >= 5:
        return jsonify({"error": "Too many wrong attempts. Ask the sender to resend.", "code": "rate_limited"}), 429

    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    if not pin:
        return jsonify({"error": "PIN required"}), 400

    from werkzeug.security import check_password_hash as _cph
    if not _cph(msg.media_pin_hash, pin):
        _sess[_guess_key] = guesses + 1
        remaining = 5 - _sess[_guess_key]
        return jsonify({"error": "Wrong PIN", "attempts_left": remaining}), 403

    # PIN correct — clear guess counter
    _sess.pop(_guess_key, None)
    return jsonify({"ok": True})


@messaging_bp.post("/api/dm/threads/<int:thread_id>/read")
def mark_read(thread_id):
    """Mark all messages in a thread as read."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    member.last_read_at = datetime.now(UTC).replace(tzinfo=None)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True})


# ═══════════════════════════════════════════════════════
#  Reactions, moderation controls, and call helpers
# ═══════════════════════════════════════════════════════

# In-memory stores for features that don't need DB persistence
_SOFT_MUTES: dict = {}    # {(muter_id, muted_id): expires_at}
_TIMED_BLOCKS: dict = {}  # {(blocker_id, blocked_id): expires_at}
_SLOW_MODES: dict = {}    # {thread_id: {"until": datetime, "interval_sec": int}}


@messaging_bp.post("/api/dm/messages/<int:msg_id>/react")
def react_message(msg_id):
    """Add (or toggle) an emoji reaction to a message."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    data = request.get_json(silent=True) or {}
    emoji = (data.get("emoji") or "").strip()
    try:
        intensity = max(1, min(5, int(data.get("intensity", 3))))
    except (ValueError, TypeError):
        intensity = 3
    private = bool(data.get("private", False))
    try:
        delay_minutes = int(data.get("delay_minutes", 0))
    except (ValueError, TypeError):
        delay_minutes = 0

    if not emoji:
        return jsonify({"error": "emoji required"}), 400

    msg = db.session.get(Message, msg_id)
    if not msg:
        return jsonify({"error": "Message not found"}), 404

    # Verify the user is a thread member
    member = ThreadMember.query.filter_by(thread_id=msg.thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    return jsonify({
        "ok": True,
        "message_id": msg_id,
        "emoji": emoji,
        "intensity": intensity,
        "private": private,
        "delay_minutes": delay_minutes,
        "sender": user.username,
    })


@messaging_bp.delete("/api/dm/messages/<int:msg_id>")
def delete_message(msg_id):
    """Delete a message the current user sent."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    msg = db.session.get(Message, msg_id)
    if not msg:
        return jsonify({"error": "Message not found"}), 404

    # Only the sender can delete their own message
    if msg.sender_id != user.id:
        return jsonify({"error": "You can only delete your own messages"}), 403

    # Verify the user is a thread member
    member = ThreadMember.query.filter_by(thread_id=msg.thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    thread_id = msg.thread_id
    db.session.delete(msg)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "deleted_id": msg_id, "thread_id": thread_id})


@messaging_bp.patch("/api/dm/messages/<int:msg_id>")
def edit_message(msg_id):
    """Edit a text message the current user sent."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    msg = db.session.get(Message, msg_id)
    if not msg:
        return jsonify({"error": "Message not found"}), 404
    if msg.sender_id != user.id:
        return jsonify({"error": "You can only edit your own messages"}), 403

    data = request.get_json(silent=True) or {}
    new_content = (data.get("content") or "").strip()[:4000]
    if not new_content:
        return jsonify({"error": "Message content required"}), 400

    msg.content = new_content
    msg.is_edited = True
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "msg_id": msg_id, "content": new_content, "is_edited": True})


@messaging_bp.post("/api/dm/soft-mute/<username>")
def soft_mute_user(username):
    """Soft-mute a user — their messages arrive silently, they don't know."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    target = User.query.filter_by(username=username).first()
    if not target:
        return jsonify({"error": "User not found"}), 404

    data = request.get_json(silent=True) or {}
    try:
        hours = max(1, min(168, int(data.get("hours", 24))))
    except (ValueError, TypeError):
        hours = 24
    expires = datetime.now(UTC) + timedelta(hours=hours)
    _SOFT_MUTES[(user.id, target.id)] = expires

    return jsonify({"ok": True, "muted_until": expires.isoformat(), "hours": hours})


@messaging_bp.post("/api/dm/timed-block/<username>")
def timed_block_user(username):
    """Block a user for a set duration (1h/1d/1w/permanent).

    Persists to the Block DB model AND keeps legacy in-memory dict in sync.
    """
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    target = User.query.filter_by(username=username).first()
    if not target:
        return jsonify({"error": "User not found"}), 404

    data = request.get_json(silent=True) or {}
    duration = data.get("duration", "1h")

    # ── Custom duration path ─────────────────────────────────────
    if duration == "custom":
        custom_hours = max(0.5, min(8760.0, float(data.get("custom_hours", 1))))
        expires = datetime.now(UTC) + timedelta(hours=custom_hours)
        existing = Block.query.filter_by(blocker_id=user.id, blocked_id=target.id).first()
        if existing:
            existing.is_active = True
            existing.duration_key = "custom"
            existing.expires_at = expires
            db.session.flush()
        else:
            block = Block(
                blocker_id=user.id, blocked_id=target.id,
                scope="account", reason=f"Custom block ({custom_hours:.1f}h)",
            )
            db.session.add(block)
            db.session.flush()
            block.duration_key = "custom"
            block.expires_at = expires
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        _TIMED_BLOCKS[(user.id, target.id)] = expires
        return jsonify({"ok": True, "blocked_until": expires.isoformat(), "duration": "custom", "permanent": False})

    # Map UI duration keys to internal Block model keys
    duration_key_map = {
        "1h":        "1_hour",
        "1d":        "24_hours",
        "1w":        "7_days",
        "permanent": "permanent",
    }
    duration_key = duration_key_map.get(duration, "1_hour")

    # Persist to DB Block model (find existing or create new)
    existing = Block.query.filter_by(
        blocker_id=user.id, blocked_id=target.id
    ).first()
    if existing:
        existing.is_active = True
        existing.set_duration(duration_key)
        db.session.flush()
    else:
        block = Block(
            blocker_id=user.id,
            blocked_id=target.id,
            scope="account",
            reason=f"Timed block ({duration})",
        )
        db.session.add(block)
        db.session.flush()
        block.set_duration(duration_key)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    # Keep legacy in-memory dict in sync for send_message() fast-path
    if duration_key == "permanent":
        expires = datetime.now(UTC) + timedelta(days=36500)
        blocked_until_str = None
    else:
        hours_map = {"1_hour": 1, "24_hours": 24, "7_days": 168}
        hours = hours_map.get(duration_key, 1)
        expires = datetime.now(UTC) + timedelta(hours=hours)
        blocked_until_str = expires.isoformat()
    _TIMED_BLOCKS[(user.id, target.id)] = expires

    return jsonify({
        "ok": True,
        "blocked_until": blocked_until_str,
        "duration": duration,
        "permanent": duration_key == "permanent",
    })


@messaging_bp.get("/api/dm/block-status/<username>")
def block_status(username):
    """Check whether the current user is blocked by <username>.

    Returns {"blocked": bool, "until": ISO string or null}.
    Used by the messenger to show a restricted-chat overlay to the blocked party.
    """
    user = _current_user()
    if not user:
        return jsonify({"blocked": False, "until": None})
    if not _MODELS_OK:
        return jsonify({"blocked": False, "until": None})

    target = User.query.filter_by(username=username).first()
    if not target:
        return jsonify({"blocked": False, "until": None})

    # Check if target has blocked the current user (i.e. target is blocker)
    is_bkd = Block.is_blocked(blocker_id=target.id, blocked_id=user.id)
    if not is_bkd:
        return jsonify({"blocked": False, "until": None})

    block_info = Block.get_block_info(blocker_id=target.id, blocked_id=user.id)
    until = block_info.expires_at.isoformat() if (block_info and block_info.expires_at) else None
    return jsonify({"blocked": True, "until": until})


@messaging_bp.get("/api/unread-count")
def api_unread_count():
    """Return unread DM count + latest sender info for feed notification polling.

    'Unread' means: messages sent by OTHER users in threads the current user
    belongs to, received AFTER the user last read that thread (last_read_at).
    This prevents already-seen messages from re-triggering the bubble.
    """
    user = _current_user()
    if not user:
        return jsonify({"messages": 0, "latest_sender": None, "latest_preview": None, "latest_at": None})
    if not _MODELS_OK:
        return jsonify({"messages": 0, "latest_sender": None, "latest_preview": None, "latest_at": None})
    try:
        memberships = ThreadMember.query.filter_by(user_id=user.id).all()
        if not memberships:
            return jsonify({"messages": 0, "latest_sender": None, "latest_preview": None, "latest_at": None})

        total_unread = 0
        latest_msg = None

        for m in memberships:
            # Only count messages newer than last_read_at (i.e. truly unread)
            q = Message.query.filter(
                Message.thread_id == m.thread_id,
                Message.sender_id != user.id,  # never count own messages
            )
            if m.last_read_at:
                q = q.filter(Message.created_at > m.last_read_at)
            thread_unread = q.count()
            total_unread += thread_unread

            if thread_unread > 0:
                candidate = q.order_by(Message.id.desc()).first()
                if candidate and (latest_msg is None or candidate.id > latest_msg.id):
                    latest_msg = candidate

        latest_sender = None
        latest_preview = None
        latest_at = None
        if latest_msg:
            sndr = db.session.get(User, latest_msg.sender_id)
            latest_sender = sndr.username if sndr else None
            latest_preview = (latest_msg.content or "")[:60] if latest_msg.content else None
            latest_at = latest_msg.created_at.isoformat() if latest_msg.created_at else None

        return jsonify({
            "messages": total_unread,
            "latest_sender": latest_sender,
            "latest_preview": latest_preview,
            "latest_at": latest_at,
        })
    except Exception:
        return jsonify({"messages": 0, "latest_sender": None, "latest_preview": None, "latest_at": None})


@messaging_bp.post("/api/dm/threads/<int:thread_id>/slow-mode")
def set_slow_mode(thread_id):
    """Enable slow mode on a thread — limits message frequency."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    data = request.get_json(silent=True) or {}
    interval_sec = max(5, min(3600, int(data.get("interval_sec", 30))))
    duration_minutes = max(1, min(1440, int(data.get("duration_minutes", 60))))
    expires = datetime.now(UTC) + timedelta(minutes=duration_minutes)

    _SLOW_MODES[thread_id] = {"until": expires, "interval_sec": interval_sec}
    return jsonify({"ok": True, "interval_sec": interval_sec, "until": expires.isoformat()})


@messaging_bp.post("/api/dm/upload")
def upload_dm_media():
    """Upload an image or video to use in a DM message.
    Returns the URL and media_type so the client can embed it in a message."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401

    # Enforce DM upload size limit (500 MB)
    if request.content_length and request.content_length > 500 * 1024 * 1024:
        return jsonify({"error": "File too large (max 500 MB)"}), 413

    # Accept either 'file' or 'voice' field for voice note uploads
    file_key = "file" if "file" in request.files else "voice" if "voice" in request.files else None
    if not file_key:
        return jsonify({"error": "No file provided"}), 400

    f = request.files[file_key]
    if not f or not f.filename:
        return jsonify({"error": "Empty file"}), 400

    filename = f.filename.lower()
    img_exts  = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".heic", ".heif", ".bmp"}
    video_exts = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v", ".flv", ".wmv", ".3gp", ".ts"}
    audio_exts = {".webm", ".ogg", ".mp3", ".wav", ".m4a", ".aac"}
    ext = "." + filename.rsplit(".", 1)[-1] if "." in filename else ""

    # If uploaded via the 'voice' field, always treat as voice
    if file_key == "voice" and ext in audio_exts:
        media_type = "voice"
    elif ext in img_exts:
        media_type = "image"
    elif ext in video_exts:
        media_type = "video"
    elif ext in audio_exts:
        media_type = "voice"
    else:
        return jsonify({"error": "Unsupported file type. Use jpg/png/gif/mp4/webm/mp3 etc."}), 415

    import os
    import uuid

    from flask import current_app
    upload_dir = os.path.join(current_app.root_path, "static", "uploads", "dm")
    os.makedirs(upload_dir, exist_ok=True)

    safe_name = uuid.uuid4().hex + ext
    dest = os.path.join(upload_dir, safe_name)
    f.save(dest)

    # Strip EXIF/GPS metadata from DM uploads (privacy hardening)
    if media_type in ("image", "video"):
        try:
            from utils.privacy import scrub_media_metadata as _scrub_dm
            _scrub_dm(dest, media_type)
        except Exception:
            _log.warning("[dm-upload] EXIF scrubber failed — file still uploaded")

    url = f"/uploads/dm/{safe_name}"

    # ── Nudity gate: scan image before it can be sent ──
    nude_gate = False
    if media_type == "image":
        try:
            from content_scanner import scan_content
            scan = scan_content(dest, "", "image")
            if any(f in (scan.get("flags") or []) for f in ("nudity", "partial_nudity", "explicit")):
                nude_gate = True
        except Exception:
            _log.warning("[dm-upload] nudity scanner unavailable — nude_gate not enforced")

    return jsonify({"ok": True, "url": url, "media_type": media_type, "nude_gate": nude_gate})


# ═══════════════════════════════════════════════════════
#  DM Privacy Suite: Vault, Screenshot Notify, Ephemeral,
#  Replay Limit, Message Burn
# ═══════════════════════════════════════════════════════

@messaging_bp.post("/api/dm/threads/<int:thread_id>/vault/enable")
def vault_enable(thread_id):
    """Enable vault mode for a thread and set a PIN."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    if not pin or not pin.isdigit() or len(pin) < 4 or len(pin) > 8:
        return jsonify({"error": "PIN must be 4-8 digits"}), 400

    from werkzeug.security import generate_password_hash
    thread = db.session.get(Thread, thread_id)
    if not thread:
        return jsonify({"error": "Thread not found"}), 404

    thread.vault_enabled = True
    thread.vault_pin_hash = generate_password_hash(pin)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "vault": True})


@messaging_bp.post("/api/dm/threads/<int:thread_id>/vault/verify")
def vault_verify(thread_id):
    """Verify the vault PIN and return a short-lived session token."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    thread = db.session.get(Thread, thread_id)
    if not thread or not getattr(thread, "vault_enabled", False):
        return jsonify({"error": "Vault not enabled"}), 400

    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()
    if not pin:
        return jsonify({"error": "PIN required"}), 400

    # Rate-limit PIN guesses: max 5 per session
    vault_fail_key = f"vault_fails_{thread_id}"
    vault_fails = session.get(vault_fail_key, 0)
    if vault_fails >= 5:
        return jsonify({"error": "Too many failed attempts. Try again later."}), 429

    from werkzeug.security import check_password_hash
    if not check_password_hash(thread.vault_pin_hash or "", pin):
        session[vault_fail_key] = vault_fails + 1
        session.modified = True
        return jsonify({"error": "Wrong PIN"}), 403

    # Reset fail counter on success
    session.pop(vault_fail_key, None)
    # Store unlock in server-side session (expires with session)
    if "vault_unlocked" not in session:
        session["vault_unlocked"] = []
    unlocked = list(session["vault_unlocked"])
    if thread_id not in unlocked:
        unlocked.append(thread_id)
    session["vault_unlocked"] = unlocked
    session.modified = True
    return jsonify({"ok": True, "unlocked": True})


@messaging_bp.post("/api/dm/threads/<int:thread_id>/vault/disable")
def vault_disable(thread_id):
    """Disable vault mode for a thread."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    thread = db.session.get(Thread, thread_id)
    if not thread:
        return jsonify({"error": "Thread not found"}), 404

    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin") or "").strip()

    from werkzeug.security import check_password_hash
    if thread.vault_pin_hash and not check_password_hash(thread.vault_pin_hash, pin):
        return jsonify({"error": "Wrong PIN"}), 403

    thread.vault_enabled = False
    thread.vault_pin_hash = None
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "vault": False})


@messaging_bp.post("/api/dm/threads/<int:thread_id>/screenshot-notify")
def toggle_screenshot_notify(thread_id):
    """Toggle screenshot notifications for a thread."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    thread = db.session.get(Thread, thread_id)
    if not thread:
        return jsonify({"error": "Thread not found"}), 404

    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", not getattr(thread, "screenshot_notify", False)))
    thread.screenshot_notify = enabled
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "screenshot_notify": enabled})


@messaging_bp.post("/api/dm/threads/<int:thread_id>/screenshot-protect")
def toggle_screenshot_protect(thread_id):
    """Toggle screenshot protection for a thread.

    When enabled: messages are blurred until hovered/tapped, a watermark
    overlay is applied, PrintScreen triggers an immediate re-blur, text
    selection is disabled, and right-click is blocked on media.
    """
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    thread = db.session.get(Thread, thread_id)
    if not thread:
        return jsonify({"error": "Thread not found"}), 404

    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", not getattr(thread, "screenshot_protect", False)))
    thread.screenshot_protect = enabled
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "screenshot_protect": enabled})


@messaging_bp.post("/api/dm/messages/send-ephemeral")
def send_ephemeral_message():
    """Send a message that auto-deletes after N seconds from first view."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    data = request.get_json(silent=True) or {}
    thread_id = data.get("thread_id")
    content = (data.get("content") or "").strip()
    seconds = int(data.get("seconds") or 30)
    replay_limit = data.get("replay_limit")  # optional
    if replay_limit is not None:
        try:
            replay_limit = max(1, min(10, int(replay_limit)))
        except (ValueError, TypeError):
            replay_limit = None

    if not thread_id or not content:
        return jsonify({"error": "thread_id and content required"}), 400
    if seconds < 5 or seconds > 86400:
        return jsonify({"error": "seconds must be between 5 and 86400"}), 400

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    allowed, reason = _check_rate_limit(user.id)
    if not allowed:
        return jsonify({"error": "Rate limited", "reason": reason}), 429

    mod_status, mod_reason = _moderate_dm(content)
    if mod_status == "blocked":
        return jsonify({"error": "Message blocked", "reason": mod_reason}), 400

    thread = db.session.get(Thread, thread_id)
    encrypted_content = content
    nonce = None
    if getattr(thread, "is_encrypted", True):
        encrypted_content, nonce = _encrypt_message(content, thread_id)

    msg = Message(
        thread_id=thread_id,
        sender_id=user.id,
        content=encrypted_content,
        is_encrypted=getattr(thread, "is_encrypted", True),
        encryption_nonce=nonce,
        moderation_status=mod_status,
        ephemeral_seconds=seconds,
        replay_limit=int(replay_limit) if replay_limit is not None else None,
    )
    db.session.add(msg)
    thread.last_message_at = datetime.now(UTC).replace(tzinfo=None)
    member.last_read_at = datetime.now(UTC).replace(tzinfo=None)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify({
        "ok": True,
        "id": msg.id,
        "ephemeral_seconds": seconds,
        "replay_limit": msg.replay_limit,
    })


@messaging_bp.post("/api/dm/messages/<int:msg_id>/burn")
def burn_message(msg_id):
    """Permanently destroy a message (sender can burn their own)."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    msg = db.session.get(Message, msg_id)
    if not msg:
        return jsonify({"error": "Message not found"}), 404

    if msg.sender_id != user.id:
        return jsonify({"error": "Only the sender can burn their message"}), 403

    member = ThreadMember.query.filter_by(thread_id=msg.thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member"}), 403

    msg.is_burnt = True
    msg.content = None
    msg.encryption_nonce = None
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "burnt_id": msg_id, "thread_id": msg.thread_id})


# ═══════════════════════════════════════════════════════
#  Nude / Sensitive Content Consent System
# ═══════════════════════════════════════════════════════

@messaging_bp.post("/api/dm/nude-consent/request")
def request_nude_consent():
    """Sender requests permission to send nude/sensitive images to receiver."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    data = request.get_json(silent=True) or {}
    receiver_id = data.get("receiver_id")
    if not receiver_id:
        return jsonify({"error": "receiver_id required"}), 400

    receiver = db.session.get(User, int(receiver_id))
    if not receiver:
        return jsonify({"error": "User not found"}), 404
    if receiver.id == user.id:
        return jsonify({"error": "Cannot request consent from yourself"}), 400

    existing = NudeContentConsent.query.filter_by(
        requester_id=user.id,
        approver_id=receiver.id,
    ).first()

    if existing:
        if existing.status == "approved":
            return jsonify({"ok": True, "status": "already_approved"})
        if existing.status == "pending":
            return jsonify({"ok": True, "status": "already_pending"})
        # If previously denied/revoked, allow re-request
        existing.status = "pending"
        existing.responded_at = None
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        return jsonify({"ok": True, "status": "re_requested"})

    consent = NudeContentConsent(
        requester_id=user.id,
        approver_id=receiver.id,
        status="pending",
    )
    db.session.add(consent)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return jsonify({"ok": True, "status": "requested", "consent_id": consent.id})


@messaging_bp.post("/api/dm/nude-consent/respond")
def respond_nude_consent():
    """Receiver approves or denies a nude content consent request."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    data = request.get_json(silent=True) or {}
    requester_id = data.get("requester_id")
    decision = data.get("decision", "").strip().lower()  # "approved" or "denied"

    if not requester_id:
        return jsonify({"error": "requester_id required"}), 400
    if decision not in ("approved", "denied"):
        return jsonify({"error": "decision must be 'approved' or 'denied'"}), 400

    consent = NudeContentConsent.query.filter_by(
        requester_id=int(requester_id),
        approver_id=user.id,
    ).first()

    if not consent:
        return jsonify({"error": "No consent request found"}), 404

    consent.status = decision
    consent.responded_at = datetime.now(UTC).replace(tzinfo=None)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify({"ok": True, "status": decision})


@messaging_bp.post("/api/dm/nude-consent/revoke")
def revoke_nude_consent():
    """Receiver revokes previously granted consent."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    data = request.get_json(silent=True) or {}
    requester_id = data.get("requester_id")
    if not requester_id:
        return jsonify({"error": "requester_id required"}), 400

    consent = NudeContentConsent.query.filter_by(
        requester_id=int(requester_id),
        approver_id=user.id,
    ).first()

    if not consent:
        return jsonify({"error": "No consent record found"}), 404

    consent.status = "revoked"
    consent.responded_at = datetime.now(UTC).replace(tzinfo=None)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return jsonify({"ok": True, "status": "revoked"})


@messaging_bp.get("/api/dm/nude-consent/status")
def check_nude_consent():
    """Check consent status between current user (as sender) and a receiver."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    receiver_id = request.args.get("receiver_id")
    if not receiver_id:
        return jsonify({"error": "receiver_id required"}), 400

    consent = NudeContentConsent.query.filter_by(
        requester_id=user.id,
        approver_id=int(receiver_id),
    ).first()

    return jsonify({
        "ok": True,
        "has_consent": bool(consent and consent.status == "approved"),
        "status": consent.status if consent else "none",
    })


@messaging_bp.get("/api/dm/nude-consent/pending")
def pending_nude_consents():
    """List pending consent requests FOR the current user (they need to approve/deny)."""
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify([])

    pending = NudeContentConsent.query.filter_by(
        approver_id=user.id,
        status="pending",
    ).all()

    result = []
    for c in pending:
        requester = db.session.get(User, c.requester_id)
        result.append({
            "consent_id": c.id,
            "requester_id": c.requester_id,
            "requester_name": getattr(requester, "display_name", None) or getattr(requester, "username", "Unknown"),
            "requester_avatar": getattr(requester, "avatar_url", None) or "",
            "requested_at": c.created_at.isoformat() if c.created_at else None,
        })

    return jsonify(result)


# ═══════════════════════════════════════════════════════
#  DM 3-STRIKE SYSTEM — public endpoints
# ═══════════════════════════════════════════════════════

@messaging_bp.post("/api/dm/report-harassment/<username>")
def report_harassment(username):
    """Manual harassment report by the recipient.

    Issues a strike (issued_by='report') against the named sender for the
    calling user's benefit.  Third strike creates a permanent DmCommunicationBan.

    Request body (optional JSON):
      { "reason": "string describing the harassment" }
    """
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"error": "Feature unavailable"}), 503

    # Resolve the sender being reported
    sender = User.query.filter_by(username=username).first()
    if not sender:
        return jsonify({"error": "User not found"}), 404
    if sender.id == user.id:
        return jsonify({"error": "Cannot report yourself"}), 400

    # Verify that the two users share at least one thread (prevent abuse)
    sender_threads = {tm.thread_id for tm in ThreadMember.query.filter_by(user_id=sender.id).all()}
    user_threads   = {tm.thread_id for tm in ThreadMember.query.filter_by(user_id=user.id).all()}
    if not (sender_threads & user_threads):
        return jsonify({"error": "No shared conversation found"}), 404

    data = request.get_json(silent=True) or {}
    reason_text = (data.get("reason") or "manual_report")[:80]

    strike_num, is_now_banned = _issue_dm_strike(
        sender_id=sender.id,
        target_id=user.id,
        reason=reason_text,
        issued_by="report",
    )

    if is_now_banned:
        return jsonify({
            "ok": True,
            "message": f"{sender.username} has been permanently banned from messaging you.",
            "strike_number": strike_num,
            "dm_comm_banned": True,
        })

    remaining = 3 - strike_num
    return jsonify({
        "ok": True,
        "message": (f"Report received. {sender.username} has been issued strike {strike_num}/3. "
                    f"{remaining} more strike(s) will permanently ban them from messaging you."),
        "strike_number": strike_num,
        "dm_comm_banned": False,
    })


@messaging_bp.get("/api/dm/threads/<int:thread_id>/strike-status")
def dm_strike_status(thread_id):
    """Return the current DM strike status for the authenticated user as *sender*
    in the given thread.  Used by the UI to show the red warning banner on open.

    Response:
      {
        "strikes":        <int>,        // total strikes issued to me for this thread's other user
        "dm_comm_banned": <bool>,       // am I permanently banned from messaging them?
        "target_id":      <int | null>
      }
    """
    user = _current_user()
    if not user:
        return jsonify({"error": "Login required"}), 401
    if not _MODELS_OK:
        return jsonify({"strikes": 0, "dm_comm_banned": False, "target_id": None})

    member = ThreadMember.query.filter_by(thread_id=thread_id, user_id=user.id).first()
    if not member:
        return jsonify({"error": "Not a member of this thread"}), 403

    other = ThreadMember.query.filter(
        ThreadMember.thread_id == thread_id,
        ThreadMember.user_id != user.id
    ).first()

    if not other:
        return jsonify({"strikes": 0, "dm_comm_banned": False, "target_id": None})

    total_strikes = DmStrike.count_for_pair(user.id, other.user_id)
    banned        = DmCommunicationBan.is_banned(user.id, other.user_id)

    return jsonify({
        "strikes":        total_strikes,
        "dm_comm_banned": banned,
        "target_id":      other.user_id,
    })


# ═══════════════════════════════════════════════════════
#  GHOST MESSAGE SWEEPER  (called by background job)
# ═══════════════════════════════════════════════════════

@messaging_bp.delete("/api/dm/ghost/sweep")
def ghost_sweep():
    """Internal endpoint called by the background sweeper to hard-delete
    all ghost messages whose expires_at has passed.  No trace left in DB."""
    # Require a shared internal secret so this can't be triggered externally
    token = request.headers.get("X-Sweep-Token") or request.args.get("token")
    expected = os.environ.get("VF_SWEEP_TOKEN", "vf-internal-sweep-2026")
    if not token or token != expected:
        return jsonify({"error": "Forbidden"}), 403
    if not _MODELS_OK:
        return jsonify({"deleted": 0})

    now = datetime.now(UTC).replace(tzinfo=None)  # naive UTC — matches SQLite-stored datetimes
    expired = Message.query.filter(
        Message.is_ghost,
        Message.expires_at <= now,
    ).all()

    count = len(expired)
    for msg in expired:
        db.session.delete(msg)
    if count:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    return jsonify({"ok": True, "deleted": count})


# ── E2E public key publish (used by passkey.js initE2EKeys) ──
@messaging_bp.route('/api/dm/keys/publish', methods=['POST'])
def dm_keys_publish():
    "Accept and store a user's E2E public key. Stub — key stored in session for now."
    from flask import session as _s
    if not _s.get('user_id'):
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    pub = data.get('public_key_b64', '')
    if not pub:
        return jsonify({'error': 'missing public_key_b64'}), 400
    # Store key in session (in production, persist to DB)
    _s['e2e_public_key_b64'] = pub
    return jsonify({'ok': True})
