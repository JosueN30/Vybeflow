"""
geo_currency.py — IP-to-currency detection for VybeFlow Pay-to-Message gate.

Uses ip-api.com (free, no API key) to resolve country from IP, then maps
country → ISO-4217 currency code + base messaging fee.

All fees are set so $1.00 USD purchasing-power-equivalent is charged
in the user's home currency. The system NEVER stores the raw IP beyond
what Flask already logs; only the resulting currency_code is persisted.

Falls back to USD if geo-lookup fails or the service is unreachable.
"""

from __future__ import annotations

import logging

_log = logging.getLogger("vybeflow.geo_currency")

# ── Country → (ISO-4217 code, base fee in minor units, human label) ───────────
# Minor units = smallest denomination (cents for USD, pence for GBP, etc.)
# Some currencies have 0 decimal places (JPY, KRW, IDR) — handled below.
#
# Fee philosophy: parity with $1.00 USD purchasing power.
_COUNTRY_CURRENCY: dict[str, tuple[str, int, str]] = {
    # ── Americas ──────────────────────────────────────────────────────────────
    "US": ("usd", 100,    "$1.00 USD"),
    "CA": ("cad", 700,    "$7.00 CAD"),
    "MX": ("mxn", 10000,  "$100.00 MXN"),
    "JM": ("jmd", 77500,  "$775.00 JMD"),
    "TT": ("ttd", 3400,   "$34.00 TTD"),
    "BB": ("bbd", 1000,   "$10.00 BBD"),
    "GY": ("gyd", 100000, "$1,000.00 GYD"),
    "BR": ("brl", 2500,   "R$25.00 BRL"),
    "CO": ("cop", 2000000,"$20,000 COP"),
    "AR": ("ars", 500000, "$5,000 ARS"),
    "CL": ("clp", 4500,   "$4,500 CLP"),   # CLP has no minor units
    "PE": ("pen", 1900,   "S/19.00 PEN"),
    # ── Europe ────────────────────────────────────────────────────────────────
    "GB": ("gbp", 400,    "£4.00 GBP"),
    "IE": ("eur", 460,    "€4.60 EUR"),
    "FR": ("eur", 460,    "€4.60 EUR"),
    "DE": ("eur", 460,    "€4.60 EUR"),
    "ES": ("eur", 460,    "€4.60 EUR"),
    "IT": ("eur", 460,    "€4.60 EUR"),
    "NL": ("eur", 460,    "€4.60 EUR"),
    "BE": ("eur", 460,    "€4.60 EUR"),
    "PT": ("eur", 460,    "€4.60 EUR"),
    "AT": ("eur", 460,    "€4.60 EUR"),
    "SE": ("sek", 5100,   "kr51.00 SEK"),
    "NO": ("nok", 5300,   "kr53.00 NOK"),
    "DK": ("dkk", 3400,   "kr34.00 DKK"),
    "PL": ("pln", 2000,   "20.00 zł PLN"),
    "CH": ("chf", 450,    "CHF 4.50"),
    "RU": ("rub", 46000,  "460.00 ₽ RUB"),
    "TR": ("try", 16000,  "160.00 ₺ TRY"),
    # ── Africa ────────────────────────────────────────────────────────────────
    "NG": ("ngn", 750000, "₦7,500.00 NGN"),
    "GH": ("ghs", 7500,   "GH₵75.00 GHS"),
    "KE": ("kes", 65000,  "KSh650.00 KES"),
    "ZA": ("zar", 9200,   "R92.00 ZAR"),
    "UG": ("ugx", 1900000,"UGX 19,000"),
    "TZ": ("tzs", 1250000,"TSh12,500 TZS"),
    "ET": ("etb", 28000,  "ETB280.00"),
    "CM": ("xaf", 300000, "FCFA3,000"),
    # ── Asia-Pacific ──────────────────────────────────────────────────────────
    "IN": ("inr", 41500,  "₹415.00 INR"),
    "PK": ("pkr", 139000, "₨1,390 PKR"),
    "BD": ("bdt", 55000,  "৳550.00 BDT"),
    "LK": ("lkr", 150000, "LKR1,500"),
    "AU": ("aud", 750,    "$7.50 AUD"),
    "NZ": ("nzd", 800,    "$8.00 NZD"),
    "CN": ("cny", 3600,   "¥36.00 CNY"),
    "JP": ("jpy", 740,    "¥740 JPY"),    # JPY has no sub-units
    "KR": ("krw", 6600,   "₩6,600 KRW"), # KRW has no sub-units
    "ID": ("idr", 7900000,"Rp79,000 IDR"),
    "PH": ("php", 28000,  "₱280.00 PHP"),
    "TH": ("thb", 17500,  "฿175.00 THB"),
    "VN": ("vnd", 12500000,"₫125,000 VND"),
    "MY": ("myr", 2300,   "RM23.00 MYR"),
    "SG": ("sgd", 680,    "$6.80 SGD"),
    "HK": ("hkd", 3900,   "$39.00 HKD"),
    "TW": ("twd", 15600,  "NT$156.00 TWD"),
    "AE": ("aed", 1840,   "18.40 AED"),
    "SA": ("sar", 1880,   "18.80 SAR"),
    "IL": ("ils", 1900,   "₪19.00 ILS"),
    # ── Default fallback ─────────────────────────────────────────────────────
    "_default": ("usd", 100, "$1.00 USD"),
}

# Currencies that use 0 decimal places — Stripe expects the full unit, not minor
_ZERO_DECIMAL_CURRENCIES = {"jpy", "krw", "clp", "idr", "vnd", "ugx", "tzs", "xaf"}


def _clean_ip(raw_ip: str) -> str:
    """Strip port and normalise an IP string (no XFF parsing — caller provides a single IP)."""
    ip = (raw_ip or "").strip()
    # Remove IPv6-mapped IPv4 prefix
    ip = ip.removeprefix("::ffff:")
    return ip or "127.0.0.1"


def detect_currency_for_ip(ip: str) -> dict:
    """
    Resolve IP → country → currency info dict.

    Returns:
        {
            "currency_code": "usd",          # lowercase ISO-4217
            "amount_minor":  500,             # Stripe-compatible minor units
            "label":         "$5.00 USD",     # human description shown on modal
            "country_code":  "US",            # 2-letter ISO-3166 (or "XX" if unknown)
            "zero_decimal":  False,           # True for JPY, KRW, etc.
        }
    Falls back to USD on any error.
    """
    clean = _clean_ip(ip)
    country = _lookup_country(clean)
    code, amount, label = _COUNTRY_CURRENCY.get(
        country,
        _COUNTRY_CURRENCY["_default"]
    )
    return {
        "currency_code": code,
        "amount_minor":  amount,
        "label":         label,
        "country_code":  country,
        "zero_decimal":  code in _ZERO_DECIMAL_CURRENCIES,
    }


def _lookup_country(ip: str) -> str:
    """Return 2-letter ISO-3166 country code for the given IP.
    Uses ip-api.com free tier (no key, 45 req/min limit).
    Returns '_default' on any failure so callers always get valid currency info.
    """
    # Loopback / private / link-local addresses → treat as US (local dev)
    # RFC-1918: 10/8, 172.16/12 (172.16.x-172.31.x), 192.168/16
    # RFC-3927 link-local: 169.254/16; RFC-6598 shared: 100.64/10
    if ip in ("127.0.0.1", "::1", "", "0.0.0.0") or ip.startswith(("10.", "192.168.", "169.254.", "100.64.")):  # noqa: S104
        return "US"
    # RFC-1918 172.16.0.0/12 covers 172.16.x.x through 172.31.x.x only
    if ip.startswith("172."):
        try:
            _second_octet = int(ip.split(".")[1])
            if 16 <= _second_octet <= 31:
                return "US"
        except (IndexError, ValueError):
            pass

    try:
        import requests as _req
        resp = _req.get(
            f"https://ip-api.com/json/{ip}",
            params={"fields": "status,countryCode"},
            timeout=2,
        )
        if resp.ok:
            data = resp.json()
            if data.get("status") == "success":
                cc = data.get("countryCode", "")
                if cc and len(cc) == 2:
                    return cc.upper()
    except Exception as exc:
        _log.debug("geo lookup failed for %s: %s", ip, exc)

    return "_default"


def get_request_ip() -> str:
    """Extract the spoof-resistant client IP from the current Flask request context."""
    from utils.client_ip import get_client_ip
    return _clean_ip(get_client_ip())


def apply_strike_multiplier(amount_minor: int,
                            multiplier: float,
                            zero_decimal: bool) -> int:
    """Return amount_minor scaled by the strike multiplier (e.g. 3x for Strike 2).
    Always returns a whole-number value safe for Stripe.
    """
    scaled = int(amount_minor * multiplier)
    # Stripe minimum is 50 cents (or 1 unit for zero-decimal currencies)
    minimum = 1 if zero_decimal else 50
    return max(scaled, minimum)


# ─────────────────────────────────────────────────────────────────────────────
# Forex utilities — dynamic fee calculation using ExchangeRate-API
# ─────────────────────────────────────────────────────────────────────────────

# Cache rates for 1 hour to avoid hammering the free API tier
_forex_cache: dict[str, tuple[float, float]] = {}   # key → (rate, timestamp)
_FOREX_TTL = 3600  # seconds


def get_forex_rate(from_currency: str, to_currency: str) -> float | None:
    """
    Fetch the exchange rate from_currency → to_currency.

    Uses ExchangeRate-API (https://www.exchangerate-api.com) free tier.
    Set EXCHANGERATE_API_KEY in environment to authenticate; if the key is
    absent the open endpoint (limited) is tried first, then falls back to
    the Frankfurter public API (no key, ECB rates).

    Returns the float rate or None on failure (caller should fall back to 1.0).
    """
    import time

    from_cur = from_currency.upper()
    to_cur   = to_currency.upper()

    if from_cur == to_cur:
        return 1.0

    cache_key = f"{from_cur}/{to_cur}"
    if cache_key in _forex_cache:
        rate, cached_at = _forex_cache[cache_key]
        if time.time() - cached_at < _FOREX_TTL:
            return rate

    rate = _fetch_forex_primary(from_cur, to_cur)
    if rate is None:
        rate = _fetch_forex_fallback(from_cur, to_cur)

    if rate is not None:
        _forex_cache[cache_key] = (rate, time.time())

    return rate


def _fetch_forex_primary(from_cur: str, to_cur: str) -> float | None:
    """Try ExchangeRate-API (needs EXCHANGERATE_API_KEY env var)."""
    api_key = os.environ.get("EXCHANGERATE_API_KEY", "")
    try:
        import requests as _req
        if api_key:
            url  = f"https://v6.exchangerate-api.com/v6/{api_key}/pair/{from_cur}/{to_cur}"
        else:
            # open endpoint — 1,500 req/month without key
            url  = f"https://open.er-api.com/v6/latest/{from_cur}"

        resp = _req.get(url, timeout=3)
        if not resp.ok:
            return None
        data = resp.json()

        if api_key:
            return float(data.get("conversion_rate", 0)) or None
        rates = data.get("rates", {})
        return float(rates.get(to_cur, 0)) or None
    except Exception as exc:
        _log.debug("forex primary failed %s/%s: %s", from_cur, to_cur, exc)
        return None


def _fetch_forex_fallback(from_cur: str, to_cur: str) -> float | None:
    """Fallback: Frankfurter API (European Central Bank rates, no key)."""
    try:
        import requests as _req
        resp = _req.get(
            "https://api.frankfurter.app/latest",
            params={"from": from_cur, "to": to_cur},
            timeout=3,
        )
        if resp.ok:
            data = resp.json()
            return float(data.get("rates", {}).get(to_cur, 0)) or None
    except Exception as exc:
        _log.debug("forex fallback failed %s/%s: %s", from_cur, to_cur, exc)
    return None


def get_default_fee_minor(home_currency: str,
                          base_usd: float = 1.00) -> tuple[int, str]:
    """
    Return the fee in minor units that equals *base_usd* USD purchasing power
    in *home_currency*.

    Example:
        get_default_fee_minor("JMD", base_usd=1.00)
        → (15500, "$1.00 equivalent in JMD")   # if 1 USD = 155 JMD

    Falls back to the static _COUNTRY_CURRENCY table if forex lookup fails.

    Returns (amount_minor, human_label).
    """

    cur = home_currency.upper()
    zero_decimal = cur.lower() in _ZERO_DECIMAL_CURRENCIES

    # Look up exchange rate
    rate = get_forex_rate("USD", cur)

    if rate and rate > 0:
        converted = base_usd * rate
        amount_minor = round(converted) if zero_decimal else round(converted * 100)
        # Stripe minimum
        minimum = 1 if zero_decimal else 50
        amount_minor = max(amount_minor, minimum)

        # Build a readable label
        label = f"{cur} {amount_minor:,}" if zero_decimal else f"{cur} {converted:.2f}"
        return amount_minor, label

    # Fallback: scan _COUNTRY_CURRENCY for a matching currency code
    for (code, amount, label) in _COUNTRY_CURRENCY.values():
        if code == cur.lower():
            return amount, label

    # Last resort: USD base
    return int(base_usd * 100), f"${base_usd:.2f} USD"


# expose os for use in helper functions above
import os
