"""
utils/client_ip.py — Spoof-resistant client IP extraction for VybeFlow.

XFF (X-Forwarded-For) is an attacker-controlled header unless the request
arrives from a trusted reverse proxy.  This module provides a single
canonical helper used everywhere in the codebase so the policy is applied
consistently.

Usage
-----
    from utils.client_ip import get_client_ip

    ip = get_client_ip(request)          # inside a Flask request context
    ip = get_client_ip()                  # convenience: uses flask.request

Configuration
-------------
Set the TRUSTED_PROXY_CIDRS environment variable to a comma-separated list
of CIDR blocks whose XFF headers should be trusted, e.g.::

    TRUSTED_PROXY_CIDRS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16

When this variable is empty (the default), the socket-level address
``request.remote_addr`` is always returned — safe for development and for
deployments where the app is exposed directly to the internet.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os

_TRUSTED_NETS: list[ipaddress.IPv4Network | ipaddress.IPv6Network] | None = None
_TRUSTED_NETS_RAW: str = ""


def _load_trusted_nets() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Parse TRUSTED_PROXY_CIDRS once per process (cached)."""
    global _TRUSTED_NETS, _TRUSTED_NETS_RAW
    raw = os.environ.get("TRUSTED_PROXY_CIDRS", "").strip()
    if _TRUSTED_NETS is not None and raw == _TRUSTED_NETS_RAW:
        return _TRUSTED_NETS
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for cidr in raw.split(","):
        cidr = cidr.strip()
        if cidr:
            with contextlib.suppress(ValueError):
                nets.append(ipaddress.ip_network(cidr, strict=False))
    _TRUSTED_NETS = nets
    _TRUSTED_NETS_RAW = raw
    return nets


def _is_trusted(ip_str: str, nets: list) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.strip())
        return any(addr in net for net in nets)
    except ValueError:
        return False


def get_client_ip(req=None) -> str:
    """Return the spoof-resistant client IP for *req* (or ``flask.request``).

    Algorithm
    ---------
    1. If ``TRUSTED_PROXY_CIDRS`` is not configured → return ``remote_addr``.
    2. Otherwise walk the XFF chain right-to-left (nearest proxy first) and
       return the first IP that is *not* in a trusted CIDR — that is the
       leftmost untrusted hop, i.e. the real client.
    3. Fall back to ``remote_addr`` if every XFF entry is trusted.
    """
    if req is None:
        from flask import request as req  # type: ignore[assignment]

    nets = _load_trusted_nets()
    if not nets:
        # No trusted proxies configured — never trust XFF.
        return (req.remote_addr or "unknown")

    xff = req.headers.get("X-Forwarded-For", "")
    if xff:
        for ip in reversed([ip.strip() for ip in xff.split(",")]):
            if not _is_trusted(ip, nets):
                return ip

    return req.remote_addr or "unknown"
