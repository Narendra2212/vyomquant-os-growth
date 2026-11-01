import os
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

DSN = os.getenv("GROWTH_DB_URL", "postgresql://growth:growth@postgres:5432/growth")


@contextmanager
def conn():
    with psycopg.connect(DSN, row_factory=dict_row) as c:
        yield c


def q(sql, params=None):
    with conn() as c:
        cur = c.execute(sql, params or ())
        return cur.fetchall() if cur.description else []


def one(sql, params=None):
    rows = q(sql, params)
    return rows[0] if rows else None
