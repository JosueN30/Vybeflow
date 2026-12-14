"""
VPN / Proxy / Tor / Datacenter IP detection.

Uses ip-api.com (free tier, no API key, 45 req/min).
All checks fail open — if the service is down or the request times out,
we allow the action rather than blocking legitimate users.

Result dict:
  {
    "is_vpn":      bool,   # VPN or anonymous proxy
    "is_hosting":  bool,   # Datacenter / cloud hosting / VPN provider ASN
    "is_tor":      bool,   # Tor exit node
    "is_flagged":  bool,   # True if ANY of the above are True
    "should_block": bool,  # True for Tor + datacenter (not for plain VPN)
    "reason":      str,    # human-readable reason string
    "ip":          str,    # IP that was checked
    "source":      str,    # "ip-api" | "local" | "skip" | "error"
  }
"""

import logging
import socket

_log = logging.getLogger("vybeflow.vpn_check")

# IPs that never need checking
_SKIP_PREFIXES = ("127.", "10.", "192.168.", "::1", "localhost")

# Cached results {ip: result_dict} — avoids hammering the API for the same IP
_cache: dict = {}

# ip-api.com free tier is HTTP-only (HTTPS requires paid plan).
# This is a server-side call only — the URL is never exposed to clients.
_API_URL = "http://ip-api.com/json/{ip}?fields=proxy,hosting,tor,query"
_TIMEOUT = 2  # seconds — must be short so signup never hangs


def _is_private_or_local(ip: str) -> bool:
    for prefix in _SKIP_PREFIXES:
        if ip.startswith(prefix):
            return True
    try:
        packed = socket.inet_pton(socket.AF_INET6, ip)
        # fc00::/7 = unique-local, fe80::/10 = link-local
        first_byte = packed[0]
        if first_byte in (0xfc, 0xfd, 0xfe):
            return True
    except OSError:
        pass
    return False


def _build_result(ip: str, is_vpn: bool, is_hosting: bool, is_tor: bool,
                  source: str, reason: str = "") -> dict:
    is_flagged = is_vpn or is_hosting or is_tor
    # Tor and pure datacenter/hosting IPs are hard-blocked at signup.
    # Plain residential VPNs are flagged but not outright blocked
    # (many privacy-conscious users legitimately use VPNs).
    should_block = is_tor or is_hosting
    if not reason:
        parts = []
        if is_tor:
            parts.append("Tor exit node")
        if is_hosting:
            parts.append("datacenter/VPN-provider IP")
        if is_vpn and not is_hosting:
            parts.append("VPN/proxy")
        reason = ", ".join(parts) if parts else ""
    return {
        "is_vpn": is_vpn,
        "is_hosting": is_hosting,
        "is_tor": is_tor,
        "is_flagged": is_flagged,
        "should_block": should_block,
        "reason": reason,
        "ip": ip,
        "source": source,
    }


def check_ip(ip: str) -> dict:
    """
    Check whether `ip` is a VPN, proxy, Tor node, or datacenter.
    Returns a result dict (see module docstring). Always fails open.
    """
    if not ip or ip == "unknown":
        return _build_result(ip or "", False, False, False, "skip")

    ip = ip.strip()

    if _is_private_or_local(ip):
        return _build_result(ip, False, False, False, "local")

    if ip in _cache:
        return _cache[ip]

    try:
        import urllib.request
        url = _API_URL.format(ip=ip)
        req = urllib.request.Request(url, headers={"User-Agent": "VybeFlow-AbuseCheck/1.0"})  # noqa: S310
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # noqa: S310
            import json
            data = json.loads(resp.read().decode("utf-8"))

        is_vpn     = bool(data.get("proxy", False))
        is_hosting = bool(data.get("hosting", False))
        is_tor     = bool(data.get("tor", False))

        result = _build_result(ip, is_vpn, is_hosting, is_tor, "ip-api")
        _cache[ip] = result  # cache for this process lifetime
        return result

    except Exception as exc:
        _log.debug("[vpn_check] ip-api lookup failed for %s: %s", ip, exc)
        # Fail open — don't block users when the check service is unavailable
        return _build_result(ip, False, False, False, "error",
                             reason="check unavailable")
