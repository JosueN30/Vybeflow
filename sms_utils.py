"""sms_utils.py ? VybeFlow SMS Security Alerts (AWS SNS)
==========================================================
Sends transactional SMS notifications for security-sensitive events:
failed login attempts, brute-force lockouts, and suspected account
takeover (hijack lock).

Requires AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (+ optional AWS_REGION)
to be set. Silently no-ops (logs only) when SNS isn't configured or the
user has no *verified* phone number ? never raises, never blocks the
request path.
"""

from __future__ import annotations

import logging
import os

_log = logging.getLogger("vybeflow.sms")


def _sns_client():
    """Return a boto3 SNS client, or None if AWS creds aren't configured."""
    aws_key = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
    aws_secret = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    if not aws_key or not aws_secret:
        return None
    try:
        import boto3
        return boto3.client(
            "sns",
            aws_access_key_id=aws_key,
            aws_secret_access_key=aws_secret,
            region_name=os.environ.get("AWS_REGION", "us-east-1").strip() or "us-east-1",
        )
    except Exception as exc:
        _log.warning("[SMS] boto3 SNS client init failed: %s", exc)
        return None


def get_verified_phone(user_id: int) -> str | None:
    """Return the user's verified phone number, or None if unset/unverified."""
    try:
        from models import UserVerification
        uv = UserVerification.query.filter_by(user_id=user_id, phone_verified=True).first()
        return uv.phone_number if uv and uv.phone_number else None
    except Exception as exc:
        _log.warning("[SMS] phone lookup failed: %s", exc)
        return None


def send_sms(phone_number: str, message: str, label: str = "security SMS") -> bool:
    """Send a transactional SMS via AWS SNS. Returns True on success."""
    if not phone_number:
        return False
    client = _sns_client()
    if not client:
        _log.info("[SMS] SNS not configured — %s not sent (dev fallback): %s", label, message)
        return False
    try:
        client.publish(
            PhoneNumber=phone_number,
            Message=message[:1500],  # SNS SMS hard cap
            MessageAttributes={"AWS.SNS.SMS.SMSType": {"DataType": "String", "StringValue": "Transactional"}},
        )
        _log.info("[SMS] %s sent to %s", label, phone_number[-4:].rjust(len(phone_number), "*"))
        return True
    except Exception as exc:
        _log.warning("[SMS] Failed to send %s: %s", label, exc)
        return False


def send_login_alert_sms(user_id: int, username: str, ip: str) -> bool:
    """First-failed-attempt alert: someone tried the password and got it wrong."""
    phone = get_verified_phone(user_id)
    if not phone:
        return False
    msg = (f"VybeFlow security alert: a failed login attempt on @{username} "
           f"from IP {ip}. Not you? Reset your password immediately.")
    return send_sms(phone, msg, label="login-failure alert SMS")


def send_lockout_sms(user_id: int, username: str) -> bool:
    """Account auto-locked (15 min) after repeated failed logins (brute-force)."""
    phone = get_verified_phone(user_id)
    if not phone:
        return False
    msg = (f"VybeFlow: your account @{username} was locked for 15 minutes after "
           f"repeated failed login attempts. If this wasn't you, reset your password.")
    return send_sms(phone, msg, label="lockout alert SMS")


def send_hijack_alert_sms(user_id: int, username: str, ip: str) -> bool:
    """Account auto-locked due to suspected takeover (new device/IP + rapid failures)."""
    phone = get_verified_phone(user_id)
    if not phone:
        return False
    msg = (f"VybeFlow SECURITY ALERT: @{username} was locked after a suspicious login "
           f"from {ip}. If this was you, verify by email to unlock. If not, your "
           f"password may be compromised — change it now.")
    return send_sms(phone, msg, label="hijack alert SMS")
