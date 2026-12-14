"""
utils/webauthn_auth.py — VybeFlow WebAuthn Passkey Helpers
===========================================================
Wraps the py_webauthn library with VybeFlow-specific logic.

Passkey UX Philosophy
---------------------
- Passkeys are the PRIMARY auth method. Passwords are the fallback.
- After a successful password login, users are automatically prompted to
  save a passkey. They never need to think about it.
- Recovery uses a time-limited signed email link that allows enrolling a
  new passkey on the new device — not resetting a password.
- Multiple passkeys per account enable seamless cross-device access.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models_security import PasskeyCredential, RecoveryToken

_log = logging.getLogger("vybeflow.webauthn")

# ── Configuration ─────────────────────────────────────────────────────────────
# Auto-detect development mode: if WEBAUTHN_RP_ID is not explicitly set and
# the app is serving on localhost / 127.0.0.1, use "localhost" so passkeys
# actually work during development.  In production, set WEBAUTHN_RP_ID in .env.
_EXPLICIT_RP_ID = os.environ.get("WEBAUTHN_RP_ID", "").strip()
RP_NAME = os.environ.get("WEBAUTHN_RP_NAME", "VybeFlow")

def _get_rp_id() -> str:
    """Return the WebAuthn Relying Party ID, auto-detecting localhost in dev.

    IMPORTANT: The WebAuthn spec prohibits IP addresses (e.g. 127.0.0.1) as
    rpId values — browsers throw SecurityError if you try. The only valid local
    rpId is "localhost". Users must access the app via http://localhost:<port>
    (not via 127.0.0.1) for passkeys to work during development.
    """
    if _EXPLICIT_RP_ID:
        return _EXPLICIT_RP_ID
    try:
        from flask import request as _req
        host = _req.host.split(":")[0]
        # All local addresses map to "localhost" — IP addresses are not valid
        # WebAuthn rpId values per the W3C spec.
        if host in ("localhost", "127.0.0.1", "0.0.0.0"):  # noqa: S104
            return "localhost"
    except (RuntimeError, ImportError):
        pass
    return "vybeflow.app"

def _get_expected_origins() -> list[str]:
    """Return the list of acceptable WebAuthn origins for the current request."""
    rp_id = _get_rp_id()
    explicit_origin = os.environ.get("WEBAUTHN_ORIGIN", "").strip()
    if explicit_origin:
        origins = [explicit_origin]
    elif rp_id == "localhost":
        # Only localhost origins are valid when rpId is "localhost".
        # 127.0.0.1 is a different origin and will still fail browser-side
        # because the WebAuthn spec forbids IP addresses as rpId.
        try:
            from flask import request as _req
            port = _req.host.split(":")[-1] if ":" in _req.host else "5000"
        except (RuntimeError, ImportError):
            port = "5000"
        origins = [
            f"http://localhost:{port}",
            f"http://127.0.0.1:{port}",
        ]
    else:
        origins = [f"https://{rp_id}"]
    return origins

# Challenge TTL stored in session (seconds) — challenges expire after this window
CHALLENGE_TTL = 300  # 5 minutes


# ── Registration ceremony ─────────────────────────────────────────────────────

def begin_registration(
    user_id: int,
    username: str,
    display_name: str,
    request,
    attachment: str | None = None,
) -> dict:
    """
    Generate registration options to send to the client.
    Stores the challenge in the session for later verification.
    Returns a JSON-serialisable dict (pass directly to navigator.credentials.create).

    attachment: "platform" (Windows Hello / Touch ID), "cross-platform" (security key /
    other device), or None (let the browser decide — shows all options).
    """
    import webauthn
    from flask import session
    from webauthn.helpers.structs import (
        AttestationConveyancePreference,
        AuthenticatorAttachment,
        AuthenticatorSelectionCriteria,
        AuthenticatorTransport,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    from models_security import PasskeyCredential

    # Exclude credentials the user already has so the authenticator doesn't prompt to overwrite
    existing = PasskeyCredential.query.filter_by(user_id=user_id, is_active=True).all()
    exclude_credentials = []
    for cred in existing:
        try:
            from webauthn.helpers import base64url_to_bytes
            exclude_credentials.append(
                PublicKeyCredentialDescriptor(
                    id=base64url_to_bytes(cred.credential_id),
                    transports=[AuthenticatorTransport(t) for t in cred.transports_list()
                                if t in ("usb","nfc","ble","internal","hybrid","smart-card")],
                )
            )
        except Exception:  # noqa: S110
            pass

    opts = webauthn.generate_registration_options(
        rp_id=_get_rp_id(),
        rp_name=RP_NAME,
        user_id=str(user_id).encode(),
        user_name=username,
        user_display_name=display_name or username,
        # resident_key = discoverable credential (allows username-less sign-in)
        # authenticator_attachment: None = any (browser chooses), "platform" = device biometrics
        # only, "cross-platform" = security key / other device only.
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
            authenticator_attachment=(
                AuthenticatorAttachment(attachment)
                if attachment in ("platform", "cross-platform")
                else None
            ),
        ),
        attestation=AttestationConveyancePreference.NONE,   # No attestation needed for passkeys
        exclude_credentials=exclude_credentials,
        timeout=60_000,
    )
    # Store challenge in session (base64url-encoded bytes)
    import base64

    from webauthn import options_to_json
    challenge_b64 = base64.urlsafe_b64encode(opts.challenge).rstrip(b"=").decode()
    session["_webauthn_reg_challenge"] = challenge_b64
    session["_webauthn_reg_challenge_ts"] = datetime.now(UTC).isoformat()
    session["_webauthn_reg_uid"] = user_id
    # Force Flask to write the session cookie on this response — without this,
    # if no other key changed, Flask may skip Set-Cookie and the next request
    # will arrive with an empty session (causing "No registration challenge").
    session.modified = True
    session.permanent = True

    return json.loads(options_to_json(opts))


def complete_registration(
    credential_json: dict,
    user_id: int,
    device_name: str | None,
    request,
    session,
) -> tuple[bool, PasskeyCredential | None, str]:
    """
    Verify the registration response from the client.
    Returns (success, credential_object, error_message).
    """
    import webauthn
    from webauthn.helpers import base64url_to_bytes
    from webauthn.helpers.structs import AuthenticatorAttestationResponse, RegistrationCredential

    from __init__ import db
    from models_security import PasskeyCredential

    # ── Retrieve and validate challenge from session ───────────────────────
    stored_challenge_b64 = session.pop("_webauthn_reg_challenge", None)
    challenge_ts_str     = session.pop("_webauthn_reg_challenge_ts", None)
    session_uid          = session.pop("_webauthn_reg_uid", None)

    if not stored_challenge_b64:
        return False, None, "No registration challenge found in session. Please restart."

    if session_uid != user_id:
        return False, None, "Session user mismatch."

    # Check challenge hasn't expired
    if challenge_ts_str:
        ts = datetime.fromisoformat(challenge_ts_str)
        if (datetime.now(UTC) - ts).total_seconds() > CHALLENGE_TTL:
            return False, None, "Registration challenge expired. Please try again."

    import base64
    challenge_bytes = base64.urlsafe_b64decode(stored_challenge_b64 + "==")

    try:
        # Build the credential object from the client JSON
        reg_credential = RegistrationCredential(
            id=credential_json["id"],
            raw_id=base64url_to_bytes(credential_json["rawId"]),
            response=AuthenticatorAttestationResponse(
                client_data_json=base64url_to_bytes(credential_json["response"]["clientDataJSON"]),
                attestation_object=base64url_to_bytes(credential_json["response"]["attestationObject"]),
            ),
            type=credential_json.get("type", "public-key"),
        )

        verification = webauthn.verify_registration_response(
            credential=reg_credential,
            expected_challenge=challenge_bytes,
            expected_rp_id=_get_rp_id(),
            expected_origin=_get_expected_origins(),
            require_user_verification=False,   # preferred but not required (allows security keys)
        )

    except Exception as exc:
        _log.warning("WebAuthn registration verification failed: %s", exc)
        return False, None, f"Passkey registration failed: {exc}"

    # ── Persist the credential ─────────────────────────────────────────────
    try:
        import base64 as _b64
        credential_id_b64 = _b64.urlsafe_b64encode(verification.credential_id).rstrip(b"=").decode()
        pubkey_b64         = _b64.urlsafe_b64encode(verification.credential_public_key).rstrip(b"=").decode()

        # Infer device platform from transports if not named
        transports_raw = credential_json.get("response", {}).get("transports") or []
        if not device_name:
            device_name = _infer_device_name(request, transports_raw)

        from utils.zero_trust import _compute_fp
        cred = PasskeyCredential(
            user_id       = user_id,
            credential_id = credential_id_b64,
            public_key    = pubkey_b64,
            sign_count    = verification.sign_count,
            transports    = json.dumps(transports_raw),
            device_name   = device_name,
            is_synced     = bool(verification.credential_backed_up),
            backup_eligible = verification.credential_backed_up,
            backup_state    = verification.credential_backed_up,
            uv_performed    = bool(verification.user_verified),
            aaguid          = str(verification.aaguid) if verification.aaguid else None,
            device_fp       = _compute_fp(request),
        )
        db.session.add(cred)
        db.session.commit()
        return True, cred, ""

    except Exception as exc:
        _log.error("WebAuthn credential save failed: %s", exc)
        db.session.rollback()
        return False, None, f"Could not save passkey: {exc}"


# ── Authentication ceremony ───────────────────────────────────────────────────

def begin_authentication(user_id: int | None, session) -> dict:
    """
    Generate authentication options.
    If user_id is None, generates a discoverable-credential (username-less) challenge.
    Returns JSON-serialisable dict for navigator.credentials.get.
    """
    import base64

    import webauthn
    from webauthn.helpers import base64url_to_bytes
    from webauthn.helpers.structs import (
        AuthenticatorTransport,
        PublicKeyCredentialDescriptor,
        UserVerificationRequirement,
    )

    allow_credentials = []
    if user_id:
        from models_security import PasskeyCredential
        creds = PasskeyCredential.query.filter_by(user_id=user_id, is_active=True).all()
        for cred in creds:
            with contextlib.suppress(Exception):
                allow_credentials.append(
                    PublicKeyCredentialDescriptor(
                        id=base64url_to_bytes(cred.credential_id),
                        transports=[AuthenticatorTransport(t) for t in cred.transports_list()
                                    if t in ("usb","nfc","ble","internal","hybrid","smart-card")],
                    )
                )

    opts = webauthn.generate_authentication_options(
        rp_id=_get_rp_id(),
        allow_credentials=allow_credentials,
        user_verification=UserVerificationRequirement.PREFERRED,
        timeout=60_000,
    )

    challenge_b64 = base64.urlsafe_b64encode(opts.challenge).rstrip(b"=").decode()
    session["_webauthn_auth_challenge"]    = challenge_b64
    session["_webauthn_auth_challenge_ts"] = datetime.now(UTC).isoformat()
    if user_id:
        session["_webauthn_auth_uid"] = user_id
    # Force Flask to write the session cookie so the challenge survives
    session.modified = True
    session.permanent = True

    from webauthn import options_to_json
    return json.loads(options_to_json(opts))


def complete_authentication(
    credential_json: dict,
    session,
    request,
) -> tuple[bool, int | None, str]:
    """
    Verify the authentication response.
    Returns (success, user_id, error_message).
    """
    import base64

    import webauthn
    from webauthn.helpers import base64url_to_bytes
    from webauthn.helpers.structs import AuthenticationCredential, AuthenticatorAssertionResponse

    from __init__ import db
    from models_security import PasskeyCredential

    stored_challenge_b64 = session.pop("_webauthn_auth_challenge", None)
    challenge_ts_str     = session.pop("_webauthn_auth_challenge_ts", None)

    if not stored_challenge_b64:
        return False, None, "No authentication challenge in session."

    if challenge_ts_str:
        ts = datetime.fromisoformat(challenge_ts_str)
        if (datetime.now(UTC) - ts).total_seconds() > CHALLENGE_TTL:
            return False, None, "Authentication challenge expired."

    challenge_bytes = base64.urlsafe_b64decode(stored_challenge_b64 + "==")

    # Look up credential by ID
    cred_id_b64  = credential_json.get("id", "")
    # Normalize to consistent base64url without padding
    stored_cred  = PasskeyCredential.query.filter_by(credential_id=cred_id_b64, is_active=True).first()
    if not stored_cred:
        # Try with padding variants
        for padding in ("", "=", "==", "==="):
            stored_cred = PasskeyCredential.query.filter_by(
                credential_id=cred_id_b64 + padding
            ).first()
            if stored_cred:
                break
    if not stored_cred:
        return False, None, "Unknown passkey. Try a different device or use email recovery."

    try:
        auth_credential = AuthenticationCredential(
            id=credential_json["id"],
            raw_id=base64url_to_bytes(credential_json["rawId"]),
            response=AuthenticatorAssertionResponse(
                client_data_json=base64url_to_bytes(credential_json["response"]["clientDataJSON"]),
                authenticator_data=base64url_to_bytes(credential_json["response"]["authenticatorData"]),
                signature=base64url_to_bytes(credential_json["response"]["signature"]),
                user_handle=base64url_to_bytes(credential_json["response"]["userHandle"])
                    if credential_json["response"].get("userHandle") else None,
            ),
            type=credential_json.get("type", "public-key"),
        )

        verification = webauthn.verify_authentication_response(
            credential=auth_credential,
            expected_challenge=challenge_bytes,
            expected_rp_id=_get_rp_id(),
            expected_origin=_get_expected_origins(),
            credential_public_key=base64url_to_bytes(stored_cred.public_key),
            credential_current_sign_count=stored_cred.sign_count,
            require_user_verification=False,
        )

    except Exception as exc:
        _log.warning("WebAuthn authentication verification failed: %s", exc)
        return False, None, f"Passkey authentication failed: {exc}"

    # ── Update sign counter (clone detection) ─────────────────────────────
    # WebAuthn spec §6.1: if sign_count > 0 and new <= stored, the authenticator
    # may be cloned. Reject the assertion and log a risk event.
    if verification.new_sign_count > 0 and verification.new_sign_count <= stored_cred.sign_count:
        _log.warning(
            "WebAuthn clone detected: cred=%s stored_count=%s new_count=%s",
            stored_cred.credential_id, stored_cred.sign_count, verification.new_sign_count,
        )
        # Revoke the credential to prevent further use of a potentially cloned key
        try:
            stored_cred.is_active = False
            db.session.commit()
        except Exception:
            db.session.rollback()
        return False, None, "Authenticator sign count regression detected. This passkey has been revoked for security. Please re-enroll."

    try:
        stored_cred.sign_count   = verification.new_sign_count
        stored_cred.last_used_at = datetime.now(UTC)
        db.session.commit()
    except Exception:
        db.session.rollback()

    user_id = stored_cred.user_id
    return True, user_id, ""


# ── Recovery token helpers ────────────────────────────────────────────────────

def create_recovery_token(
    user_id: int,
    purpose: str,
    request,
    ttl_minutes: int = 15,
) -> str:
    """
    Create a secure, single-use recovery token and return the raw token.
    The hash is stored in the DB; only the raw token is emailed.
    """
    import secrets as _sec

    from __init__ import db
    from models_security import RecoveryToken
    from utils.zero_trust import _get_ip

    raw_token  = _sec.token_hex(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

    rec = RecoveryToken(
        user_id       = user_id,
        token_hash    = token_hash,
        purpose       = purpose,
        requesting_fp = None,
        requesting_ip = _get_ip(request)[:45],
        expires_at    = datetime.now(UTC) + timedelta(minutes=ttl_minutes),
    )
    db.session.add(rec)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return raw_token


def consume_recovery_token(raw_token: str) -> tuple[bool, RecoveryToken | None, str]:
    """
    Validate and consume a recovery token.
    Returns (success, token_record, error_message).
    """
    from __init__ import db
    from models_security import RecoveryToken

    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    rec = RecoveryToken.query.filter_by(token_hash=token_hash).first()

    if not rec:
        return False, None, "Invalid recovery link."
    if not rec.is_valid():
        return False, None, "This recovery link has expired or already been used."

    rec.is_used = True
    rec.used_at = datetime.now(UTC)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return False, None, "Recovery token update failed."

    return True, rec, ""


# ── Internal helpers ──────────────────────────────────────────────────────────

def _infer_device_name(request, transports: list) -> str:
    ua = (request.headers.get("User-Agent") or "").lower()
    if "iphone" in ua:
        return "iPhone"
    if "ipad" in ua:
        return "iPad"
    if "android" in ua:
        return "Android Device"
    if "macintosh" in ua or "mac os x" in ua:
        return "Mac"
    if "windows" in ua:
        return "Windows PC"
    if "linux" in ua:
        return "Linux Device"
    if "internal" in transports:
        return "This Device"
    if "usb" in transports:
        return "Security Key"
    return "New Device"
