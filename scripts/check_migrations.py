#!/usr/bin/env python3
"""Apply every migration twice, report the schema it produced, and probe what it refuses.

`migrate.run()` executes all files on every application startup, so "applies cleanly" and
"applies cleanly a second time" are different claims and both have to hold. Running this is
faster than the full suite when the thing under test is a new migration.

The third thing it does is attempt the writes the schema is supposed to reject. A constraint
that exists is not a constraint that works: `pg_get_constraintdef` says the CHECK is written,
only an INSERT that comes back rejected says it refuses. Every probe runs in its own savepoint
inside one transaction that is always rolled back, so the script leaves no row behind.

Usage: GROWTH_DB_URL=postgresql://... python scripts/check_migrations.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from growth_api.app import migrate  # noqa: E402
from growth_api.app.db import DSN, one, q, tone, tq  # noqa: E402

INTERESTING = (
    "organisations", "jobs", "notifications", "notification_preferences",
    "tasks", "task_assignees", "task_updates", "task_status_history",
    "task_attachments", "task_dependencies", "task_deadline_alerts",
    "media_assets", "media_variants", "video_projects", "video_project_events",
    "social_accounts", "social_content_items", "social_platform_targets",
    "social_approvals",
    "chat_groups", "chat_group_members", "chat_group_capabilities",
    "chat_messages", "chat_message_revisions", "chat_attachments",
    "chat_reactions", "chat_pins", "chat_read_positions", "chat_oversight_reads",
)

#: Columns a later file adds to a pre-existing table. Checked by name because an `ADD COLUMN IF
#: NOT EXISTS` that silently did nothing is the failure mode these guard.
INTERESTING_COLUMNS = (
    ("users", "org_id"),
    ("organisations", "auto_publish_enabled"),
    ("organisations", "require_second_reviewer"),
    ("organisations", "chat_ownership_transfer_enabled"),
    ("organisations", "chat_retention_days"),
)

#: The writes 016 is supposed to reject. Each entry is a sentence naming what is attempted, the
#: constraint or unique index that must do the rejecting, and the one statement that attempts it.
#: Named placeholders are filled from the ids `_seed_probe_world` returns.
#:
#: The expected name is asserted, not just the failure: a write refused by the wrong constraint
#: is a different schema from the one the design describes, and it would pass a bare
#: "this raised something" check. `e.diag.constraint_name` carries the index name for a unique
#: violation and the constraint name for a CHECK or foreign key.
REFUSALS = (
    # R3.2, second half: at most one live `owner` membership per group. Carol is the actor here
    # rather than Bob because Bob already holds a live membership, which would make
    # `uq_chat_members_live` a second candidate and the reported constraint name ambiguous.
    ("a second live owner in one group", "uq_chat_members_one_owner",
     "INSERT INTO chat_group_members (org_id, group_id, user_id, group_role)"
     " VALUES (1, %(group)s, %(carol)s, 'owner')"),
    # R2.6: adding a member twice is a database error, not two rows that disagree about a role.
    ("a duplicate live membership", "uq_chat_members_live",
     "INSERT INTO chat_group_members (org_id, group_id, user_id, group_role)"
     " VALUES (1, %(group)s, %(bob)s, 'member')"),
    # R1.4: case-folded, whitespace-trimmed uniqueness within the organisation.
    ("a case-folded duplicate group name", "uq_chat_groups_name",
     "INSERT INTO chat_groups (org_id, name, owner_user_id, created_by)"
     " VALUES (1, '  PROBE GROUP  ', %(alice)s, %(alice)s)"),
    # R29.4: the composite foreign key holds every child row's org_id equal to its group's.
    ("a child row whose org_id disagrees with its parent's", "chat_members_group",
     "INSERT INTO chat_group_members (org_id, group_id, user_id, group_role)"
     " VALUES (%(other_org)s, %(group)s, %(carol)s, 'member')"),
    # R16.3: the grace-period arithmetic in R4.5 reads deleted_at, so a status and a stamp that
    # disagree would make a group either unrestorable or immortal.
    ("a deleted group with no deletion timestamp", "chat_groups_deleted_stamp",
     "UPDATE chat_groups SET status = 'deleted' WHERE id = %(group)s"),
    # R1.2: the trimmed name is 1 to 80 characters.
    ("an 81-character group name", "chat_groups_name_len",
     "INSERT INTO chat_groups (org_id, name, owner_user_id, created_by)"
     " VALUES (1, repeat('n', 81), %(alice)s, %(alice)s)"),
    # R5.3: at most 4000 characters of body.
    ("a 4,001-character message body", "chat_messages_body_len",
     "INSERT INTO chat_messages (org_id, group_id, author_id, body)"
     " VALUES (1, %(group)s, %(alice)s, repeat('b', 4001))"),
    # R7.2: a removal cannot exist without the >= 10-character reason the author is owed.
    ("a 9-character moderation reason", "chat_messages_removal_reason",
     "UPDATE chat_messages SET removed_at = now(), removed_by = %(alice)s,"
     " removal_reason = repeat('r', 9) WHERE id = %(message)s"),
    # R8.5: five attachments are seeded, so a sixth has no legal seq to take -- 6 is outside the
    # CHECK and 1 to 5 are already held by `uq_chat_attachments_seq`.
    ("a sixth attachment on one message", "chat_attachments_seq_cap",
     "INSERT INTO chat_attachments (org_id, group_id, message_id, seq, uploader_id, filename,"
     " mime, bytes, sha256, storage_key) VALUES (1, %(group)s, %(message)s, 6, %(alice)s,"
     " 'probe.png', 'image/png', 1, repeat('a', 64), 'probe/6')"),
    # R9.7: at most one reaction per key per user per message, which is the primary key.
    ("a repeated reaction", "chat_reactions_pkey",
     "INSERT INTO chat_reactions (org_id, message_id, user_id, reaction_key)"
     " VALUES (1, %(message)s, %(alice)s, 'up')"),
    # R16.6: the accepted retention range is a property of the column, so no settings screen,
    # migration or psql session can write 7 days.
    ("a 7-day retention value", "organisations_chat_retention_range",
     "UPDATE organisations SET chat_retention_days = 7 WHERE id = 1"),
)


class _Accepted(Exception):
    """Raised inside a probe's savepoint when a statement that must be refused succeeded."""


def _seed_probe_world(c) -> dict[str, int]:
    """Insert the smallest world the refusal probes need, in the caller's transaction.

    Three users rather than two: one probe needs a user who is *not* already a live member, so
    that exactly one unique index can refuse it.
    """
    def user(email: str, name: str) -> int:
        return tone(c, "INSERT INTO users (email, name, role, org_id)"
                       " VALUES (%s, %s, 'editor', 1) RETURNING id", (email, name))["id"]

    ids = {
        "alice": user("chat-probe-alice@example.invalid", "Probe Alice"),
        "bob": user("chat-probe-bob@example.invalid", "Probe Bob"),
        "carol": user("chat-probe-carol@example.invalid", "Probe Carol"),
    }
    ids["other_org"] = tone(c, "INSERT INTO organisations (name, slug)"
                               " VALUES ('Chat Probe Org', 'chat-probe-org') RETURNING id")["id"]
    ids["group"] = tone(c, "INSERT INTO chat_groups (org_id, name, owner_user_id, created_by)"
                           " VALUES (1, 'Probe Group', %(alice)s, %(alice)s) RETURNING id",
                        ids)["id"]
    tq(c, "INSERT INTO chat_group_members (org_id, group_id, user_id, group_role) VALUES"
          " (1, %(group)s, %(alice)s, 'owner'), (1, %(group)s, %(bob)s, 'member')", ids)
    ids["message"] = tone(c, "INSERT INTO chat_messages (org_id, group_id, author_id, body)"
                             " VALUES (1, %(group)s, %(alice)s, 'probe') RETURNING id",
                          ids)["id"]
    tq(c, "INSERT INTO chat_attachments (org_id, group_id, message_id, seq, uploader_id,"
          " filename, mime, bytes, sha256, storage_key)"
          " SELECT 1, %(group)s, %(message)s, s, %(alice)s, 'probe.png', 'image/png', 1,"
          " repeat('a', 64), 'probe/' || s FROM generate_series(1, 5) AS s", ids)
    tq(c, "INSERT INTO chat_reactions (org_id, message_id, user_id, reaction_key)"
          " VALUES (1, %(message)s, %(alice)s, 'up')", ids)
    return ids


def check_refusals() -> list[str]:
    """Attempt every statement in `REFUSALS` and return the ones the schema did not refuse.

    One connection, one outer transaction, one savepoint per probe, and an unconditional
    rollback at the end. The savepoint is what makes eleven probes possible on one seeded world:
    an integrity error poisons the transaction until it is rolled back, and rolling back to a
    savepoint keeps the seed rows.
    """
    failures: list[str] = []
    with psycopg.connect(DSN, row_factory=dict_row) as c:
        with c.transaction() as outer:
            ids = _seed_probe_world(c)
            for what, expected, sql in REFUSALS:
                try:
                    with c.transaction():
                        c.execute(sql, ids)
                        raise _Accepted
                except _Accepted:
                    print(f"  ACCEPTED: {what} -- {expected} did not refuse it")
                    failures.append(f"{what}: accepted, {expected} did not refuse it")
                except psycopg.errors.IntegrityError as e:
                    got = e.diag.constraint_name
                    if got == expected:
                        print(f"  refused:  {what} -> {got} ({e.sqlstate})")
                    else:
                        print(f"  MISNAMED: {what} -> {got}, expected {expected}")
                        failures.append(f"{what}: {expected} expected, {got} refused it")
                except psycopg.Error as e:
                    print(f"  BROKEN PROBE: {what} -> {type(e).__name__}: {e}")
                    failures.append(f"{what}: the probe itself failed, {type(e).__name__}")
            # Not a failure path. The probes are read-only by intent and the seed exists only to
            # give them something to collide with, so nothing here is ever meant to commit.
            raise psycopg.Rollback(outer)
    return failures


def main() -> int:
    first = migrate.run()
    second = migrate.run()
    print(f"applied {len(first)} files, re-applied {len(second)} with no error")

    missing = [t for t in INTERESTING
               if not one("SELECT 1 FROM information_schema.tables "
                          "WHERE table_schema='public' AND table_name=%s", (t,))]
    if missing:
        print("MISSING TABLES:", missing)
        return 1

    role_check = one("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint "
                     "WHERE conname = 'users_role_check'")
    print("users_role_check:", role_check["d"] if role_check else "ABSENT")
    if not role_check or "manager" not in role_check["d"]:
        print("FAIL: the manager role is not in the users_role_check constraint")
        return 1

    orgs = q("SELECT id, name, slug FROM organisations ORDER BY id")
    print("organisations:", orgs)
    if not orgs or orgs[0]["id"] != 1:
        print("FAIL: organisation 1 was not seeded")
        return 1

    nextval = one("SELECT nextval(pg_get_serial_sequence('organisations','id')) AS n")["n"]
    print("organisations id sequence next value:", nextval)
    if nextval <= orgs[-1]["id"]:
        print("FAIL: the sequence would collide with a seeded row")
        return 1

    for table, column in INTERESTING_COLUMNS:
        present = one("SELECT count(*) AS n FROM information_schema.columns "
                      "WHERE table_name=%s AND column_name=%s", (table, column))
        print(f"{table}.{column} present:", bool(present["n"]))
        if not present["n"]:
            print(f"FAIL: {table}.{column} was not added")
            return 1

    print(f"refusal probes ({len(REFUSALS)}, each in a savepoint, all rolled back):")
    accepted = check_refusals()
    if accepted:
        print("FAIL: the schema did not refuse what it must:")
        for line in accepted:
            print("  -", line)
        return 1

    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
