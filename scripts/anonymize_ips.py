"""scripts/anonymize_ips.py
===========================
Standalone script / cron-job runner for IP auto-anonymisation.

Usage
-----
    # Anonymise all IPs older than 24 hours (default)
    python scripts/anonymize_ips.py

    # Custom retention window
    python scripts/anonymize_ips.py --hours 48

    # Dry-run (print count, don't write)
    python scripts/anonymize_ips.py --dry-run

Cron example (run daily at 03:00)
    0 3 * * * /path/to/venv/bin/python /path/to/scripts/anonymize_ips.py >> /var/log/vybeflow_ip_anon.log 2>&1

Env vars
--------
PRIVACY_IP_PEPPER   64-char hex string used as HMAC key for the hash.
                    Must be consistent across runs; rotate quarterly at most.
                    Auto-generated (ephemeral) if not set — produce a warning.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC

# Allow running from the repo root or from the scripts/ subdirectory
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Hash stale IP addresses in the system_log table."
    )
    parser.add_argument(
        "--hours", type=int, default=24,
        help="Anonymise IPs in rows older than this many hours (default: 24)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Count matching rows without writing any changes",
    )
    args = parser.parse_args()

    from datetime import datetime, timedelta

    from __init__ import db
    from app import create_app
    from models import SystemLog
    from utils.privacy import _looks_like_raw_ip, anonymize_stale_ips

    app, _ = create_app()

    with app.app_context():
        if args.dry_run:
            cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=args.hours)
            # Filter in Python (SQLite lacks regex)
            rows = (
                SystemLog.query
                .filter(SystemLog.created_at < cutoff)
                .filter(SystemLog.ip_address.isnot(None))
                .all()
            )
            raw_count = sum(1 for r in rows if _looks_like_raw_ip(r.ip_address))
            print(f"[dry-run] {raw_count} row(s) with raw IPs older than {args.hours}h "
                  f"would be anonymised.")
            return

        updated = anonymize_stale_ips(db, hours=args.hours)
        print(
            f"[anonymize_ips] {updated} IP record(s) anonymised "
            f"(retention window: {args.hours}h)."
        )


if __name__ == "__main__":
    main()
