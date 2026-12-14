"""
VybeFlow — Account Hijack Detection Guard
==========================================
Detects anomalous logins that suggest account takeover:
  • Completely new IP subnet (no trusted device, no recent match)
  • After multiple failed attempts in rapid succession (brute-force precursor)

On detection:
  1. Sets user.hijack_locked = True in DB
  2. Sends emergency email to the real account owner
  3. Records a RiskEvent for the audit log
"""

from __future__ import annotations

import ipaddress
import logging
import os
from datetime import UTC, datetime, timedelta

_log = logging.getLogger("vybeflow.hijack_guard")

# ─── helpers ────────────────────────────────────────────────────────────────

def _ip_prefix(ip: str, prefix_len: int = 24) -> str:
    """Return the /24 (IPv4) or /48 (IPv6) network prefix as a string."""
    try:
        net = ipaddress.ip_network(f"{ip}/{prefix_len}", strict=False)
        return str(net.network_address)
    except Exception:
        return ip[:10]


def _send_hijack_email(user, current_ip: str, lock_reason: str) -> None:
    """Send hijack alert and recovery instructions to the account owner."""
    try:
        from email_utils import _send_email
        recover_url = os.environ.get("VYBEFLOW_BASE_URL", "http://127.0.0.1:5000")
        recover_url = f"{recover_url.rstrip('/')}/unlock-account/{user.username}"

        subject = "🚨 VybeFlow Security Alert — Your Account May Have Been Hijacked"
        html = f"""
<div style="font-family:sans-serif;max-width:560px;margin:auto;background:#0e0e0e;color:#f0f0f0;border-radius:12px;padding:32px;">
  <h2 style="color:#ff3b3b;margin-top:0;">⚠️ Account Security Alert</h2>
  <p>Hi <strong>@{user.username}</strong>,</p>
  <p>We detected a <strong>suspicious login</strong> to your VybeFlow account from an unrecognised
     location. As a precaution, your account has been <strong>temporarily locked</strong>.</p>
  <table style="font-size:13px;line-height:1.8;color:#ccc;">
    <tr><td style="padding-right:16px;color:#888;">Suspicious IP</td><td>{current_ip}</td></tr>
    <tr><td style="padding-right:16px;color:#888;">Reason</td><td>{lock_reason}</td></tr>
    <tr><td style="padding-right:16px;color:#888;">Time (UTC)</td><td>{datetime.now(UTC).replace(tzinfo=None).strftime('%Y-%m-%d %H:%M')}</td></tr>
  </table>
  <br>
  <p>If <strong>this was you</strong>, click below to verify your identity and regain access:</p>
  <a href="{recover_url}" style="display:inline-block;background:#7b3ff2;color:#fff;padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:bold;">Secure My Account →</a>
  <hr style="border-color:#333;margin-top:28px;">
  <p style="font-size:12px;color:#666;">
    If you didn't attempt to log in, change your password immediately and contact
    <a href="mailto:support@vybeflow.com" style="color:#7b3ff2;">support@vybeflow.com</a>.
  </p>
  <p style="font-size:11px;color:#444;">VybeFlow Security Team · Automated Alert</p>
</div>
"""
        plain = (
            f"Security Alert for @{user.username}\n\n"
            f"A suspicious login was detected from IP {current_ip}.\n"
            f"Reason: {lock_reason}\n"
            f"Your account has been locked as a precaution.\n\n"
            f"To regain access, visit:\n{recover_url}\n\n"
            f"If this was not you, change your password immediately.\n"
        )
        _send_email(
            to_email=user.email,
            subject=subject,
            html_body=html,
            plain_body=plain,
            label="hijack alert email",
        )
    except Exception as exc:
        _log.warning("[HijackGuard] email send failed (non-fatal): %s", exc)


def check_for_hijack(user, current_ip: str, db_session) -> bool:
    """
    Analyse the current login and lock the account if hijack is suspected.

    Returns True if account was locked (caller should redirect to locked page).
    Returns False if login looks normal.
    """
    if not user or not current_ip:
        return False

    # Never double-lock
    if getattr(user, 'hijack_locked', False):
        return True

    reason: str | None = None

    last_ip = getattr(user, 'last_login_ip', None)
    last_at = getattr(user, 'last_login_at', None)

    if last_ip and last_ip != current_ip:  # noqa: SIM102
        # Check if they share the same /24 subnet
        if _ip_prefix(last_ip) != _ip_prefix(current_ip):
            # Check trusted devices table first
            try:
                from models_security import TrustedDevice
                trusted = TrustedDevice.query.filter_by(
                    user_id=user.id,
                    is_active=True,
                ).all()
                ip_prefix_now = _ip_prefix(current_ip)
                if not any(  # noqa: SIM102
                    getattr(td, 'ip_prefix', None) == ip_prefix_now
                    for td in trusted
                ):
                    # Completely unknown network — but only flag if login happened
                    # within a short window (rapid succession suggests credential stuffing)
                    if last_at and (datetime.now(UTC).replace(tzinfo=None) - last_at) < timedelta(hours=1):
                        reason = (
                            f"Login from new IP subnet ({current_ip}) within 1 hour of "
                            f"previous login from different subnet ({last_ip})"
                        )
            except Exception:  # noqa: S110
                pass

    if reason is None:
        # Check for a burst of failed attempts immediately before this success
        # (brute-force: tried many passwords then hit the right one)
        _recent_failures = getattr(user, '_hijack_recent_failures', 0)
        if _recent_failures >= 8:
            reason = (
                f"Successful login after {_recent_failures} consecutive failures "
                f"from IP {current_ip} — possible credential-stuffing attack"
            )

    if reason:
        try:
            user.hijack_locked    = True
            user.hijack_locked_at = datetime.now(UTC).replace(tzinfo=None)
            user.hijack_reason    = reason[:255]
            db_session.commit()
        except Exception as _db_err:
            _log.error("[HijackGuard] DB write failed: %s", _db_err)
            db_session.rollback()

        # Record in the risk event log
        try:
            from models_security import RiskEvent
            ev = RiskEvent(
                user_id=user.id,
                event_type="hijack_lock",
                ip_address=current_ip,
                risk_score=95,
                details=reason,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
            db_session.add(ev)
            db_session.commit()
        except Exception:  # noqa: S110
            pass

        _send_hijack_email(user, current_ip, reason)
        try:
            from sms_utils import send_hijack_alert_sms
            send_hijack_alert_sms(user.id, user.username, current_ip)
        except Exception as _sms_err:
            _log.warning("[HijackGuard] SMS alert failed (non-fatal): %s", _sms_err)
        _log.warning("[HijackGuard] LOCKED user=%r ip=%r reason=%r", user.username, current_ip, reason)
        return True

    # Normal login — update last_login_ip / last_login_at
    try:
        user.last_login_ip = current_ip
        user.last_login_at = datetime.now(UTC).replace(tzinfo=None)
        db_session.commit()
    except Exception as _upd_err:
        _log.warning("[HijackGuard] IP update failed (non-fatal): %s", _upd_err)
        db_session.rollback()

    return False
