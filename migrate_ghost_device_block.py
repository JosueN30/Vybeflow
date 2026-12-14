"""
Migration: create ghost_device_block table.
Run once:  python migrate_ghost_device_block.py
"""
from app import create_app

app, _ = create_app()
with app.app_context():
    from __init__ import db

    sql = """
    CREATE TABLE IF NOT EXISTS ghost_device_block (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        protector_id     INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE,
        fingerprint_hash VARCHAR(255) NOT NULL,
        created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (protector_id, fingerprint_hash)
    );
    CREATE INDEX IF NOT EXISTS ix_ghost_device_fp        ON ghost_device_block (fingerprint_hash);
    CREATE INDEX IF NOT EXISTS ix_ghost_device_protector ON ghost_device_block (protector_id);
    """

    with db.engine.connect() as conn:
        for stmt in sql.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    conn.execute(db.text(stmt))
                    conn.commit()
                    print(f"[OK] {stmt[:60]}...")
                except Exception as e:
                    print(f"[ERROR] {e}")

    print("\nDone. ghost_device_block table is ready.")
