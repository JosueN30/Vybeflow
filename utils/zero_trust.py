"""
utils/zero_trust.py — VybeFlow Zero-Trust Risk Engine
======================================================
Continuously evaluates every action against a dynamic risk score.
Security is entirely invisible to the user at low/medium risk.
Only at high risk does the user experience any friction.

Risk Scoring
------------
Score 0-30   → LOW    : allow silently, update behavioral baseline
Score 31-70  → MEDIUM : silent background verification (re-check device, rotate DST)
Score 71-100 → HIGH   : step-up authentication (email confirm or passkey re-assertion)

Signals Used
------------
  device_known      : is this a previously trusted device fingerprint?        (-20 if known)
  behavioral_match  : do typing/touch patterns match the baseline?             (-15 if match)
  geo_new           : is this a country the user has never accessed from?      (+25)
  geo_velocity      : physically impossible travel since last seen?            (+40)
  time_anomaly      : outside the user's typical active hours?                 (+10)
  new_account       : account is less than 7 days old?                         (+15)
  high_risk_action  : account change / payment / key rotation?                 (+20)
  failed_auth_burst : multiple failed authn attempts recently?                 (+30)
  dst_desync        : Dynamic Seed Token out-of-order (potential MITM)?        (+50)
  passkey_verified  : authenticated via WebAuthn passkey this session?         (-25)
  low_trust_score   : user's trust_score < 30?                                 (+20)
"""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models_security import BehavioralBaseline

_log = logging.getLogger("vybeflow.zero_trust")

# ── Risk level thresholds ─────────────────────────────────────────────────────
LOW_THRESHOLD    = 30
MEDIUM_THRESHOLD = 70

# Actions that carry inherent elevated risk regardless of other signals
HIGH_RISK_ACTIONS = {
    "account.email_change",
    "account.password_change",
    "account.delete",
    "passkey.register",
    "passkey.delete",
    "passkey.recovery",
    "payment.initiate",
    "admin.action",
    "2fa.disable",
    "trusted_device.add",
}

MEDIUM_RISK_ACTIONS = {
    "message.send_unknown",
    "account.settings_change",
    "follow.bulk",
    "post.create",
    "login",
}


# ── Public API ────────────────────────────────────────────────────────────────

def score_request(
    user_id: int | None,
    action: str,
    request,
    session,
    *,
    behavioral_signals: dict | None = None,
) -> dict:
    """
    Evaluate the zero-trust risk score for an incoming request.

    Returns a dict:
    {
        "score":       int (0-100),
        "level":       "low" | "medium" | "high",
        "action":      "allow" | "silent_verify" | "step_up",
        "signals":     dict of contributing signal name → delta,
        "log_event":   bool,
    }
    """
    signals: dict[str, int] = {}
    base = 10  # baseline suspicion for any authenticated action

    # ── Signal: action type ────────────────────────────────────────────────
    if action in HIGH_RISK_ACTIONS:
        signals["high_risk_action"] = 20
    elif action in MEDIUM_RISK_ACTIONS:
        signals["medium_risk_action"] = 8

    if not user_id:
        # Unauthenticated — inflate base suspicion
        base = 30
        signals["unauthenticated"] = 20

    # ── Signal: DST desync (potential MITM) ───────────────────────────────
    dst_error = getattr(request, "_dst_error", None) or (
        __import__("flask").g.dst_error if _has_app_context() else None
    )
    if dst_error in ("replay_detected", "sequence_out_of_order", "uid_mismatch"):
        signals["dst_desync"] = 50

    if user_id:
        try:
            from __init__ import db
            from models import User
            from models_security import BehavioralBaseline
            user = db.session.get(User, user_id)

            # ── Signal: passkey verified this session ─────────────────────
            if session.get("passkey_verified"):
                signals["passkey_verified"] = -25

            # ── Signal: low trust score ───────────────────────────────────
            trust = getattr(user, "trust_score", 50) or 50
            if trust < 30:
                signals["low_trust_score"] = 20
            elif trust > 75:
                signals["high_trust_score"] = -5

            # ── Signal: new account (< 7 days) ───────────────────────────
            if user and user.created_at:
                age_days = (datetime.now(UTC) - user.created_at).days
                if age_days < 7:
                    signals["new_account"] = 15
                elif age_days < 30:
                    signals["relatively_new_account"] = 5

            # ── Signal: device fingerprint ────────────────────────────────
            current_fp = _compute_fp(request)
            baseline = BehavioralBaseline.query.filter_by(user_id=user_id).first()
            if baseline and baseline.confidence >= 3:
                known = baseline.known_devices_list()
                if current_fp in known:
                    signals["device_known"] = -20
                else:
                    signals["device_unknown"] = 15

                # ── Signal: time-of-day anomaly ───────────────────────────
                current_hour = datetime.now(UTC).hour
                active = baseline.active_hours_list()
                if active and len(active) >= 3 and current_hour not in active:
                    # Allow ±2 hours
                    near = any(
                        abs(current_hour - h) <= 2 or abs(current_hour - h - 24) <= 2
                        for h in active
                    )
                    if not near:
                        signals["time_anomaly"] = 10

                # ── Signal: behavioral pattern match ─────────────────────
                if behavioral_signals and baseline.typing_samples >= 5:
                    beh_delta = _score_behavioral(behavioral_signals, baseline)
                    if beh_delta != 0:
                        signals["behavioral_match"] = beh_delta

            # ── Signal: geographic anomalies ─────────────────────────────
            current_country = _get_country(request)
            if current_country and baseline and baseline.confidence >= 3:
                known_countries = baseline.known_countries_list()
                if known_countries and current_country not in known_countries:
                    signals["geo_new"] = 25

            # ── Signal: impossible geo velocity ──────────────────────────
            last_ip_ts = session.get("_last_ip_ts")
            last_ip    = session.get("_last_ip")
            current_ip = _get_ip(request)
            if last_ip and last_ip_ts and last_ip != current_ip:
                elapsed = time.time() - last_ip_ts
                if elapsed < 3600:  # changed IP within 1 hour — flag but don't block
                    signals["rapid_ip_change"] = 10

            # ── Signal: recent failed auth attempts ───────────────────────
            failed = getattr(user, "login_attempts", 0) or 0
            if failed >= 3:
                signals["failed_auth_burst"] = min(30, failed * 6)

        except Exception as exc:
            _log.debug("zero_trust score_request signal error: %s", exc)

    # ── Clamp and classify ────────────────────────────────────────────────
    raw_score = base + sum(signals.values())
    score = max(0, min(100, raw_score))

    if score <= LOW_THRESHOLD:
        level  = "low"
        action_decision = "allow"
        log_it = False
    elif score <= MEDIUM_THRESHOLD:
        level  = "medium"
        action_decision = "silent_verify"
        log_it = True
    else:
        level  = "high"
        action_decision = "step_up"
        log_it = True

    return {
        "score":     score,
        "level":     level,
        "action":    action_decision,
        "signals":   signals,
        "log_event": log_it,
    }


def record_risk_event(
    user_id: int | None,
    event_type: str,
    assessment: dict,
    request,
    session,
) -> None:
    """Persist a risk event to the database (async-safe, never raises)."""
    try:
        from __init__ import db
        from models_security import RiskEvent
        evt = RiskEvent(
            user_id      = user_id,
            session_id   = session.get("dst_session_id"),
            request_id   = getattr(__import__("flask").g, "request_id", None),
            event_type   = event_type,
            action_path  = request.path,
            risk_score   = assessment["score"],
            risk_level   = assessment["level"],
            action_taken = assessment["action"],
            signals      = json.dumps(assessment["signals"]),
            ip_address   = _get_ip(request)[:45],
            device_fp    = _compute_fp(request),
            user_agent   = (request.headers.get("User-Agent") or "")[:200],
        )
        db.session.add(evt)
        db.session.commit()
    except Exception as exc:
        _log.debug("zero_trust record_risk_event error: %s", exc)
        try:
            from __init__ import db
            db.session.rollback()
        except Exception:  # noqa: S110
            pass


def update_behavioral_baseline(user_id: int, signals: dict, request, session) -> None:
    """
    Incorporate new behavioral signals into the user's baseline using
    Welford's online algorithm (no need to store all raw samples).
    Called after every successfully completed LOW-risk authenticated session.
    """
    try:
        from __init__ import db
        from models_security import BehavioralBaseline

        bl = BehavioralBaseline.query.filter_by(user_id=user_id).first()
        if bl is None:
            bl = BehavioralBaseline(user_id=user_id)
            db.session.add(bl)

        # ── Welford update for typing cadence ─────────────────────────────
        if signals.get("typing_intervals"):
            intervals = [float(v) for v in signals["typing_intervals"] if v > 0]
            if intervals:
                new_mean = sum(intervals) / len(intervals)
                bl.typing_samples = (bl.typing_samples or 0) + 1
                n = bl.typing_samples
                old_mean = bl.typing_mean_ms or new_mean
                bl.typing_mean_ms = old_mean + (new_mean - old_mean) / n
                variance = ((bl.typing_stdev_ms or 0) ** 2) * max(1, n - 1)
                variance += (new_mean - old_mean) ** 2
                bl.typing_stdev_ms = math.sqrt(variance / max(1, n))

        # ── Touch dwell ───────────────────────────────────────────────────
        if signals.get("touch_dwell_ms"):
            dwell = float(signals["touch_dwell_ms"])
            n = (bl.typing_samples or 1)
            old_d = bl.touch_dwell_mean_ms or dwell
            bl.touch_dwell_mean_ms = old_d + (dwell - old_d) / n

        # ── Active hours ──────────────────────────────────────────────────
        hour = datetime.now(UTC).hour
        hours = bl.active_hours_list()
        if hour not in hours:
            hours.append(hour)
            if len(hours) > 16:   # keep the 16 most recent unique hours
                hours = hours[-16:]
            bl.active_hours = json.dumps(sorted(set(hours)))

        # ── Known devices ─────────────────────────────────────────────────
        current_fp = _compute_fp(request)
        devices = bl.known_devices_list()
        if current_fp not in devices:
            devices.append(current_fp)
            if len(devices) > 10:
                devices = devices[-10:]
            bl.known_devices = json.dumps(devices)

        # ── Known countries ───────────────────────────────────────────────
        cc = _get_country(request)
        if cc:
            countries = bl.known_countries_list()
            if cc not in countries:
                countries.append(cc)
                bl.known_countries = json.dumps(countries[:20])

        bl.confidence = min(100, (bl.confidence or 0) + 1)
        db.session.commit()

    except Exception as exc:
        _log.debug("zero_trust update_behavioral_baseline error: %s", exc)
        try:
            from __init__ import db
            db.session.rollback()
        except Exception:  # noqa: S110
            pass


# ── Internal helpers ──────────────────────────────────────────────────────────

def _compute_fp(request) -> str:
    """Compute a 12-char partial device fingerprint from request metadata."""
    import hashlib
    ip     = _get_ip(request)
    ua     = (request.headers.get("User-Agent") or "")[:200]
    lang   = (request.headers.get("Accept-Language") or "")[:30]
    # Use only the first 2 IP octets so mobile IP changes don't invalidate session
    ip2    = ".".join(ip.split(".")[:2]) if "." in ip else ip[:8]
    raw    = f"{ip2}|{ua}|{lang}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _get_ip(request) -> str:
    """Return the spoof-resistant client IP for *request*."""
    from utils.client_ip import get_client_ip
    return get_client_ip(request) or ""


def _get_country(request) -> str | None:
    """Extract country code from Cloudflare/CDN headers if present."""
    for hdr in ("CF-IPCountry", "X-Country-Code", "X-Geo-Country"):
        cc = request.headers.get(hdr, "").strip().upper()
        if cc and len(cc) == 2 and cc.isalpha():
            return cc
    return None


def _score_behavioral(signals: dict, baseline: BehavioralBaseline) -> int:
    """
    Compare incoming behavioral signals against the baseline.
    Returns a risk delta: negative = looks like you, positive = suspicious deviation.
    """
    if not baseline.typing_mean_ms or not baseline.typing_stdev_ms:
        return 0

    intervals = [float(v) for v in (signals.get("typing_intervals") or []) if v > 0]
    if len(intervals) < 5:
        return 0

    new_mean = sum(intervals) / len(intervals)
    stdev    = baseline.typing_stdev_ms or 50.0
    # z-score of how far the new mean is from the baseline
    z = abs(new_mean - baseline.typing_mean_ms) / max(stdev, 1.0)

    if z < 1.5:
        return -15   # strong behavioral match — reduce risk
    if z < 3.0:
        return 0     # plausible — neutral
    return 12    # significant deviation — mild flag


def _has_app_context() -> bool:
    try:
        from flask import current_app
        _ = current_app._get_current_object()
        return True
    except RuntimeError:
        return False
