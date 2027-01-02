"""Migration 050 on an empty database, on one that stops at 049 and holds data, and run again."""
from __future__ import annotations

from agentkit import schema  # noqa: F401

import os
import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from growth_api.app.migrate import SQL_DIR

FILES = sorted(SQL_DIR.glob("*.sql"))
NEW = next(n for n, f in enumerate(FILES) if f.name.startswith("050_"))
SHAPE = """SELECT table_name, column_name, data_type, is_nullable, column_default
           FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2"""
RULES = """SELECT conrelid::regclass::text AS t, conname, pg_get_constraintdef(oid) AS d FROM pg_constraint
           WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2"""


@pytest.fixture
def empty():
    """A database of its own, dropped afterwards."""
    home, name, made = os.environ["GROWTH_DB_URL"], f"mig050_{uuid.uuid4().hex[:10]}", []
    with psycopg.connect(home, autocommit=True) as admin:
        def make():
            at = f"{name}_{len(made)}"
            try:
                admin.execute(f'CREATE DATABASE "{at}"')
            except psycopg.errors.InsufficientPrivilege:
                pytest.skip("this database user cannot create a database")
            made.append((at, psycopg.connect(make_conninfo(home, dbname=at), autocommit=True,
                                             row_factory=dict_row)))
            return made[-1][1]
        yield make
        for at, c in made:
            c.close()
            admin.execute(f'DROP DATABASE "{at}"')


def apply(c, files) -> None:
    with c.transaction():
        for f in files:
            c.execute(f.read_text("utf-8"))


def seen(c) -> tuple[list, list]:
    return c.execute(SHAPE).fetchall(), c.execute(RULES).fetchall()


def test_fresh_upgraded_and_repeated_all_give_the_same_schema_and_keep_old_work(empty):
    fresh, old = empty(), empty()
    apply(fresh, FILES)
    apply(old, FILES[:NEW])
    user = old.execute("""INSERT INTO users (email, name, role, password_hash)
                          VALUES ('a@example.test', 'A', 'owner', 'x') RETURNING id""").fetchone()["id"]
    old.execute("INSERT INTO tasks (title, status, created_by) VALUES ('Old work', 'in_progress', %s)", (user,))
    before = old.execute("SELECT * FROM tasks").fetchall()
    apply(old, FILES[NEW:])
    assert seen(old) == seen(fresh)
    after = old.execute("SELECT * FROM tasks").fetchall()
    assert [{k: r[k] for k in before[0]} for r in after] == before
    assert old.execute("SELECT count(*) AS n FROM agent_tasks").fetchone()["n"] == 0
    apply(old, FILES)
    assert seen(old) == seen(fresh) and old.execute("SELECT * FROM tasks").fetchall() == after
