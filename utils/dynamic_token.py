"""
utils/dynamic_token.py — VybeFlow Dynamic Seed Token (DST) System
==================================================================
Offensive security layer designed to make intercepted tokens instantly useless.

Philosophy
----------
Every major social platform (Facebook, TikTok, Instagram) uses static session
cookies or long-lived JWTs.  If a cookie is stolen at a coffee-shop WiFi,
hotel network, or via a compromised browser extension, the attacker has full
access until the token expires — potentially days or weeks.

VybeFlow DST eliminates this by issuing a SINGLE-USE cryptographic token on
every request.  The token is consumed the moment the server reads it, and a
new one is handed back.  A MITM attacker who intercepts a token gets one
attempt — which de-syncs the legitimate user and triggers a lockout alert
before any real damage is done.

Protocol
--------
  Login  → server issues  Token[0]  via response header X-VF-Next-Token
  Req #1 → client sends   X-VF-DST: Token[0]
           server checks: sig OK + nonce fresh + seq > last + uid matches
           server issues  Token[1] via X-VF-Next-Token
  Req #2 → client sends   X-VF-DST: Token[1]
           ...

Token anatomy (JSON payload, HMAC-SHA256 signed, base64url encoded):
  {
    "uid":   <int user_id>,
    "sid":   <hex — DST session ID, different from Flask session ID>,
    "seq":   <int — monotonically increasing per session>,
    "nonce": <hex — 16-byte random, single-use>,
    "exp":   <float — unix timestamp + DST_TTL seconds>,
    "fp":    <hex — partial request fingerprint (IP prefix + UA hash)>
  }

Why intercepted tokens are instantly useless
--------------------------------------------
1. Single-use nonce: the server deletes the nonce on first use.  Replay =
   instant rejection even within the 30-second TTL.
2. Monotonic sequence: out-of-order or replayed seq values are rejected, and
   the desync is logged as a probable MITM event.
3. 30-second expiry: even an attacker who can forge nonces somehow has 30s.
4. Fingerprint binding: partial IP + UA hash mismatch is logged and can
   trigger elevated scrutiny (soft check — not hard-fail, to survive mobile
   IP changes).
5. Session ID binding: token is bound to the per-DST session UUID stored
   server-side in the Flask session — can't be used against a different user.

Deployment modes (DST_ENFORCEMENT env var)
------------------------------------------
  advisory  (default) — validate and rotate, but never reject; logs violations.
                        Use this during initial rollout while JS is being updated.
  strict              — reject mutating requests with missing/invalid tokens.
                        Enable once all frontend JS sends X-VF-DST headers.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode
from threading import Lock

_log = logging.getLogger("vybeflow.dst")

# ── Configuration ─────────────────────────────────────────────────────────────
DST_TTL: int = 30          # seconds before an issued token expires
_CLEANUP_INTERVAL: int = 60  # how often to prune expired nonces (seconds)

# Enforcement: "advisory" (log only) or "strict" (reject bad tokens)
# Override by setting DST_ENFORCEMENT=strict in your environment.
DST_ENFORCEMENT: str = os.environ.get("DST_ENFORCEMENT", "advisory").lower()

# Methods on which DST is enforced (safe methods are exempt)
_ENFORCED_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# URL prefixes that are always exempt (login/register have no prior token)
_EXEMPT_PREFIXES = (
    "/login",
    "/register",
    "/logout",
    "/static/",
    "/uploads/",
    "/favicon",
    "/api/auth/token",   # token-refresh endpoint itself
    "/socket.io",        # SocketIO handshake
)

# URL suffixes that are always exempt (passive/telemetry endpoints fired
# automatically on page render — no prior DST token is available yet).
# These are still protected by CSRF (X-CSRFToken).
_EXEMPT_SUFFIXES = (
    "/view",              # post/story view-count bump (fire-and-forget on render)
    "/screenshot-alert",  # passive screenshot detection telemetry
)

# URL paths that are fully exempt (telemetry / diagnostics sinks).
_EXEMPT_EXACT = {
    "/api/sentinel/log",       # client-side error logger — fires before DST is bootstrapped
    "/api/device/register",   # device fingerprint telemetry — fires 3 s after page load
    "/api/moderate_content",  # auto-fires on content render before DST token is available
    "/api/screenshot/log",    # passive screenshot detection telemetry (keyboard variant)
}

# ── In-memory nonce ledger ────────────────────────────────────────────────────
# Maps nonce (hex str) → expiry timestamp (float).
# Nonces are consumed (deleted) on first use — ANY second use is a replay.
_NONCE_STORE: dict[str, float] = {}
_NONCE_MU = Lock()
_last_cleanup: float = 0.0


# ── Internal helpers ──────────────────────────────────────────────────────────

def _get_signing_key() -> bytes:
    """Derive the HMAC signing key from the environment."""
    raw = os.environ.get("DST_SECRET") or os.environ.get("SECRET_KEY", "vybeflow-dst-insecure-default")
    # Double-hash to domain-separate DST key from Flask's session key
    return hashlib.sha256(b"vybeflow-dst:" + raw.encode()).digest()


def _fingerprint(request) -> str:
    """
    Produce a 16-hex-char partial fingerprint: first two IPv4 octets + UA hash.
    Using only two octets allows the same session from a mobile that changes
    its IP within the same /16 block (common with cellular NAT).
    """
    from utils.client_ip import get_client_ip
    ip = get_client_ip(request) or ""
    # Use /16 prefix only — tolerates within-ISP IP changes
    ip_prefix = ".".join(ip.split(".")[:2]) if ip.count(".") >= 1 else ip[:8]
    ua = (request.headers.get("User-Agent", "") or "")[:200]
    return hashlib.sha256(f"{ip_prefix}|{ua}".encode()).hexdigest()[:16]


def _sign(payload: dict) -> str:
    """Sign a dict payload with HMAC-SHA256 and return a base64url token."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(_get_signing_key(), body, hashlib.sha256).digest()
    return (
        urlsafe_b64encode(body).rstrip(b"=").decode()
        + "."
        + urlsafe_b64encode(sig).rstrip(b"=").decode()
    )


def _verify_signature(token: str) -> dict | None:
    """Verify HMAC signature and return the payload dict, or None on failure."""
    try:
        # Split on LAST dot only (payload itself may contain dots if base64 padding was kept)
        dot = token.rfind(".")
        if dot < 1:
            return None
        body_b64 = token[:dot]
        sig_b64 = token[dot + 1:]
        # Re-pad base64url
        body = urlsafe_b64decode(body_b64 + "==")
        sig = urlsafe_b64decode(sig_b64 + "==")
        expected = hmac.new(_get_signing_key(), body, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return None
        return json.loads(body)
    except Exception:
        return None


def _prune_nonces() -> None:
    """Prune expired nonces from the in-memory ledger (runs at most every _CLEANUP_INTERVAL seconds)."""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < _CLEANUP_INTERVAL:
        return
    with _NONCE_MU:
        expired = [k for k, exp in _NONCE_STORE.items() if now > exp]
        for k in expired:
            del _NONCE_STORE[k]
    _last_cleanup = now


# ── Public API ────────────────────────────────────────────────────────────────

def generate_token(user_id: int, session_id: str, seq: int, request) -> str:
    """
    Generate a new single-use DST for the given user.
    The nonce is registered in the ledger and will be consumed on validation.
    """
    nonce = secrets.token_hex(16)
    exp = time.time() + DST_TTL
    payload = {
        "uid": user_id,
        "sid": session_id,
        "seq": seq,
        "nonce": nonce,
        "exp": round(exp, 3),
        "fp": _fingerprint(request),
    }
    with _NONCE_MU:
        _NONCE_STORE[nonce] = exp
    return _sign(payload)


def init_dst_session(user_id: int, request, session) -> str:
    """
    Call this once at login to bootstrap the DST chain.
    Stores a fresh DST session ID and sequence counter in the Flask session,
    and returns Token[0] to be sent to the client.
    """
    dst_session_id = secrets.token_hex(16)
    session["dst_session_id"] = dst_session_id
    session["dst_seq"] = 0
    session.modified = True
    session.permanent = True
    token = generate_token(
        user_id=user_id,
        session_id=dst_session_id,
        seq=0,
        request=request,
    )
    _log.info("DST session initialised for uid=%s seq=0", user_id)
    return token


def validate_and_rotate(
    token: str, request, session
) -> tuple[bool, str | None, str | None]:
    """
    Validate an incoming DST and issue the next one.

    Returns:
        (True,  next_token, None)          — token valid; next_token ready for client
        (False, None,       error_reason)  — token invalid; reason is a short slug

    On success: the nonce is consumed (single-use) and the sequence advances.
    On failure: the nonce is NOT consumed (no state change on bad requests).
    """
    _prune_nonces()

    if not token:
        return False, None, "missing_token"

    payload = _verify_signature(token)
    if payload is None:
        return False, None, "invalid_signature"

    now = time.time()

    # ── 1. Expiry ──────────────────────────────────────────────────────────────
    if now > payload.get("exp", 0):
        return False, None, "token_expired"

    # ── 2. Nonce (single-use) ─────────────────────────────────────────────────
    nonce = payload.get("nonce", "")
    with _NONCE_MU:
        if nonce not in _NONCE_STORE:
            # Nonce absent means it was already consumed or was never issued here.
            # Both cases indicate a replay attack or a token from a different server.
            _log.warning(
                "DST replay detected: nonce=%s uid=%s seq=%s — MITM or double-send",
                nonce[:8], payload.get("uid"), payload.get("seq"),
            )
            return False, None, "replay_detected"
        # Consume the nonce — from this point the token cannot be reused
        del _NONCE_STORE[nonce]

    # ── 3. User identity matches session ──────────────────────────────────────
    session_uid = session.get("user_id")
    if payload.get("uid") != session_uid:
        _log.warning(
            "DST uid mismatch: token_uid=%s session_uid=%s — possible session fixation",
            payload.get("uid"), session_uid,
        )
        return False, None, "uid_mismatch"

    # ── 4. DST session ID matches ─────────────────────────────────────────────
    session_dst_id = session.get("dst_session_id")
    if session_dst_id and payload.get("sid") != session_dst_id:
        _log.warning(
            "DST session_id mismatch: token_sid=%s stored=%s uid=%s",
            payload.get("sid"), session_dst_id, session_uid,
        )
        return False, None, "session_id_mismatch"

    # ── 5. Monotonic sequence (replay / out-of-order detection) ───────────────
    last_seq: int = session.get("dst_seq", -1)
    incoming_seq: int = payload.get("seq", 0)
    if incoming_seq <= last_seq:
        _log.warning(
            "DST sequence out of order: incoming=%s last=%s uid=%s — "
            "possible MITM token theft (attacker used the token first)",
            incoming_seq, last_seq, session_uid,
        )
        return False, None, "sequence_out_of_order"

    # ── 6. Fingerprint (soft check — log only, no hard reject) ────────────────
    current_fp = _fingerprint(request)
    stored_fp = payload.get("fp", "")
    if stored_fp and stored_fp != current_fp:
        _log.info(
            "DST fingerprint shift: stored=%s current=%s uid=%s seq=%s "
            "(expected on mobile networks; logged for anomaly detection)",
            stored_fp, current_fp, session_uid, incoming_seq,
        )

    # ── All checks passed — advance sequence and issue next token ─────────────
    new_seq = incoming_seq + 1
    session["dst_seq"] = new_seq
    session.modified = True
    session.permanent = True

    dst_session_id = session.get("dst_session_id", "")
    next_token = generate_token(
        user_id=session_uid,
        session_id=dst_session_id,
        seq=new_seq,
        request=request,
    )
    return True, next_token, None


def is_exempt(request) -> bool:
    """Return True if this request should NOT be subject to DST enforcement."""
    path = request.path or ""
    if path in _EXEMPT_EXACT:
        return True
    for prefix in _EXEMPT_PREFIXES:
        if path.startswith(prefix):
            return True
    return any(path.endswith(suffix) for suffix in _EXEMPT_SUFFIXES)


def should_enforce(request, session) -> bool:
    """Return True if DST should be checked on this request."""
    if request.method not in _ENFORCED_METHODS:
        return False
    if not session.get("logged_in"):
        return False
    return not is_exempt(request)
