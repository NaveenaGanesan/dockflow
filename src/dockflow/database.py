"""PostgreSQL connections and checksum-verified, transactional SQL migrations."""

from hashlib import sha256
from importlib.resources import files

import psycopg
from psycopg.rows import dict_row


def connect(database_url: str):
    return psycopg.connect(database_url, row_factory=dict_row, connect_timeout=5)


def migrate(database_url: str) -> None:
    migrations = sorted(
        path for path in files("dockflow").joinpath("migrations").iterdir()
        if path.name.endswith(".sql")
    )
    with connect(database_url) as conn:
        # Concurrent startup/migration attempts cannot race on schema creation.
        conn.execute("SELECT pg_advisory_xact_lock(42024001)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name text PRIMARY KEY, checksum text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        applied = {row["name"]: row["checksum"] for row in conn.execute("SELECT * FROM schema_migrations")}
        if applied.keys() - {path.name for path in migrations}:
            raise RuntimeError("Database has migrations unknown to this application")
        for path in migrations:
            sql = path.read_text(encoding="utf-8")
            checksum = sha256(sql.encode()).hexdigest()
            if path.name in applied:
                if applied[path.name] != checksum:
                    raise RuntimeError(f"Applied migration was modified: {path.name}")
                continue
            conn.execute(sql, prepare=False)
            conn.execute("INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)", (path.name, checksum))
