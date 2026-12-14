"""
Migration: create tables for Risk-Triggered Micro-Verification.
  - account_risk_profile   (risk classification per account)
  - biometric_ban_hash     (face descriptor hashes of banned users)
  - liveness_check         (audit log of each verification attempt)

Run once:  python migrate_liveness.py
"""
from app import create_app

app, _ = create_app()
with app.app_context():
    from __init__ import db

    statements = [
        # account_risk_profile
        """CREATE TABLE IF NOT EXISTS account_risk_profile (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id             INTEGER NOT NULL UNIQUE REFERENCES user(id) ON DELETE CASCADE,
            low_trust           BOOLEAN NOT NULL DEFAULT 0,
            risk_reason         VARCHAR(120),
            liveness_cleared    BOOLEAN NOT NULL DEFAULT 0,
            liveness_cleared_at DATETIME,
            liveness_attempts   INTEGER NOT NULL DEFAULT 0,
            liveness_blocked    BOOLEAN NOT NULL DEFAULT 0,
            biometric_match_id  INTEGER,
            created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_risk_user       ON account_risk_profile (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_risk_low_trust  ON account_risk_profile (low_trust)",

        # biometric_ban_hash
        """CREATE TABLE IF NOT EXISTS biometric_ban_hash (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            banned_user_id      INTEGER REFERENCES user(id) ON DELETE SET NULL,
            descriptor_sha256   VARCHAR(64) NOT NULL UNIQUE,
            descriptor_json     TEXT NOT NULL,
            source              VARCHAR(40) NOT NULL DEFAULT 'ban_trigger',
            created_by_admin    INTEGER REFERENCES user(id) ON DELETE SET NULL,
            created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_biometric_banned  ON biometric_ban_hash (banned_user_id)",
        "CREATE INDEX IF NOT EXISTS ix_biometric_sha256  ON biometric_ban_hash (descriptor_sha256)",

        # liveness_check
        """CREATE TABLE IF NOT EXISTS liveness_check (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
            consent_given   BOOLEAN NOT NULL DEFAULT 0,
            consent_text    TEXT,
            ip_address      VARCHAR(45),
            outcome         VARCHAR(20) NOT NULL DEFAULT 'pending',
            matched_ban_id  INTEGER REFERENCES biometric_ban_hash(id) ON DELETE SET NULL,
            action_taken    VARCHAR(40),
            created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS ix_liveness_user     ON liveness_check (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_liveness_outcome  ON liveness_check (outcome)",
    ]

    with db.engine.connect() as conn:
        for stmt in statements:
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                conn.execute(db.text(stmt))
                conn.commit()
                first_line = stmt.split('\n')[0][:70]
                print(f"[OK] {first_line}…")
            except Exception as e:
                print(f"[ERROR] {e}")

    print("\nDone. Liveness verification tables are ready.")
    print("Next step: copy face-api.js model files to static/face_models/")
    print("  https://github.com/justadudewhohacks/face-api.js/tree/master/weights")
    print("  Required: tiny_face_detector_model-* and face_recognition_model-*")
