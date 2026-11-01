"""Applies every SQL file in app/sql/ in order on startup. Each file is idempotent
(IF NOT EXISTS / CREATE OR REPLACE), so existing deployments pick up new tables and columns
on the next deploy. An advisory lock stops two processes migrating at once."""
from pathlib import Path

from .db import conn

SQL_DIR = Path(__file__).parent / "sql"


def run() -> list[str]:
    applied = []
    with conn() as c:
        c.execute("SELECT pg_advisory_lock(727274)")
        try:
            for f in sorted(SQL_DIR.glob("*.sql")):
                c.execute(f.read_text())
                applied.append(f.name)
            c.commit()
        finally:
            c.execute("SELECT pg_advisory_unlock(727274)")
    return applied
