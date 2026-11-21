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
    """Run one statement on its own connection and return the rows.

    One trap worth knowing, because the error message does not point at it: `params or ()`
    passes a tuple even when the caller passed nothing, so psycopg parses the statement for
    placeholders **every** time. A literal percent sign in the SQL therefore has to be written
    `%%`, or psycopg raises *"only '%s', '%b', '%t' are allowed as placeholders"*. This bites on
    `LIKE 'prefix%'`, where the percent is pattern syntax rather than a placeholder.
    """
    with conn() as c:
        cur = c.execute(sql, params or ())
        return cur.fetchall() if cur.description else []


def one(sql, params=None):
    rows = q(sql, params)
    return rows[0] if rows else None


@contextmanager
def tx():
    """One connection and one transaction, for an operation whose statements must all land or
    none of them.

    `q` and `one` open, commit and close a connection per statement. That is the right default
    for this application -- almost every write is a single statement, and a connection per
    statement means no pool to exhaust and no transaction left open by a slow renderer. It is
    the wrong tool for an operation that writes several rows which only make sense together: a
    task status change writes the task row, a `task_status_history` row and a `task_updates`
    row, and a crash between them leaves a status nobody can account for.

    Usage, with `tq` and `tone` below for the same dict-row ergonomics as `q` and `one`:

        with tx() as c:
            task = tone(c, "UPDATE tasks SET status = %s WHERE id = %s RETURNING *", (...))
            tq(c, "INSERT INTO task_status_history (...) VALUES (...)", (...))

    `psycopg.Connection.transaction()` commits on a clean exit and rolls back on any exception,
    so the failure path needs no `except` at the call site.
    """
    with psycopg.connect(DSN, row_factory=dict_row) as c:
        with c.transaction():
            yield c


def tq(c, sql, params=None):
    """`q`, against a caller-held connection inside `tx()`."""
    cur = c.execute(sql, params or ())
    return cur.fetchall() if cur.description else []


def tone(c, sql, params=None):
    """`one`, against a caller-held connection inside `tx()`."""
    rows = tq(c, sql, params)
    return rows[0] if rows else None
