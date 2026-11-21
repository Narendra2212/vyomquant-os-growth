# Implementation Plan: Growth OS chat and marketplace

## Overview

Implementation language is **Python**, as `design.md` and every module in `growth_api/app/` already
use. The feature adds two modules (`chat.py`, `marketplace.py`), two migrations (`016_chat.sql`,
`017_marketplace.sql`), two test modules, two strategy modules and 32 property test files. It edits
five existing files only where an edit is unavoidable: `main.py`, `jobs.py`, `nav.py`, `safe.py` and
`.env.example`. It adds no package to `growth_api/requirements.txt`, no Compose service and no
scheduler (R29.5, R29.6, R29.7).

**Chat is built first, and the reason is bounded waste, not size.** Chat rests on no unresolved
product input. The marketplace rests on assumption A1 — the product owner has still not answered the
marketplace ownership question (`docs/growth-os-expansion.md` §4 decision 2), and A1 is assumed to be
option (a). Putting chat first means that if A1 comes back as option (b), the work already spent is
chat plus the marketplace core that survives (`ACTIONS`, `check_action`, `perform`, the decision
history, the fingerprint, the compliance gate, the review screens, notifications and audit), and only
tasks 16, 19 and parts of 20 are rewritten. If A1 comes back as option (c), tasks 13 to 22 are dropped
whole. Nothing in tasks 1 to 12 depends on the answer.

The two modules are internally sequential because each is one file: `chat.py` grows across tasks 3 to
10 and `marketplace.py` across tasks 14 to 21. Every task leaves the application importable and the
module's own test file passing.

**Non-Goal NG1 holds throughout.** No task adds a social platform connector in any form.
`publishing.CONNECTORS` stays empty, and `marketplace.PUBLICATION_INTERFACE` is created empty with a
test asserting it stays empty (R26.1).

### Running tests on this host

The suite needs a live PostgreSQL. Docker is absent and the native PostgreSQL 16 `bin/` is empty, so
the WSL Ubuntu-24.04 PostgreSQL 16 cluster on port 5433 is the only working database:

```powershell
wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/<repo>/scripts/dev_test_db.sh
# use the DSN that script prints -- it carries the WSL VM address, NOT 127.0.0.1
$env:GROWTH_DB_URL='postgresql://growth:growth@<printed-address>:5433/vqtest'
```

Three things about that, each learned by losing a run to it:

- **Use the printed address, never 127.0.0.1.** The WSL2 localhost relay fails intermittently with
  `server closed the connection unexpectedly` while the cluster is perfectly healthy. The VM address
  always works and changes when WSL restarts, which is why the script prints it.
- **Hold the VM open for the duration.** WSL shuts the VM down when nothing is running in it, which
  kills the cluster mid-run. In a second terminal:
  `wsl -d Ubuntu-24.04 -u root -- bash -c "while true; do sleep 60; done"`.
- **Verify the module, not the suite.** Roughly 50 ms per connection and `db.q` opens one per
  statement by design, so a 120-case file takes 8 to 15 minutes and the full suite is far longer.
  Every task below names the narrowest command that proves it: `pytest tests/test_chat.py` for a chat
  change, `pytest tests/test_prop_<name>.py` for one property, and
  `python scripts/check_migrations.py` — which applies every migration twice and checks named tables
  and columns — for a schema-only change.

### Traps that have already cost real debugging time in this repository

Each one is repeated in the task where it bites, because none of them fails loudly:

- **A literal percent in SQL must be written `%%`.** `db.q` always passes a params tuple, so psycopg
  always parses placeholders. This bites on `LIKE 'prefix%'`.
- **psycopg binds `%s` in SQL *text* order.** A placeholder in a SELECT expression binds before the
  WHERE clause parameters. `tasks.list_tasks` silently handed `org_id` to a status filter this way; it
  raised nothing. `BODY_SQL` puts a `%s` in the SELECT list of every message read, so every such query
  in `chat.py` is exposed to it.
- **`%s` as a strftime code is a platform extension absent on Windows.** The task deadline dedupe key
  used it and raised `Invalid format string`.

### Invariants `tests/test_repo_state.py` enforces, which no task may break

`docker-compose.yml` declares exactly the five services `postgres`, `growth-api`, `n8n`, `caddy`,
`backup`; every migration matches `^\d{3}_.+\.sql$` and contains `IF NOT EXISTS` or
`CREATE OR REPLACE`; `001`–`004` are SHA-256 pinned and must stay byte-identical;
`scripts/sync_env_example.py --check` and `scripts/sync_readme_products.py --check` both run in the
suite.

## Tasks

- [x] 1. Carry the three requirement amendments the design surfaced

  The design found three contradictions inside the contract. They were deliberately **not** folded
  back into `requirements.md`, to avoid churning a document 30 requirements long for three lines. Each
  amendment is therefore applied **in these tasks** and nowhere else, and each sub-task below is the
  authoritative record of one. The record lands in
  `.kiro/specs/growth-os-chat-and-marketplace/amendments.md`, one section per amendment, naming the
  requirement amended, the contradiction, the resolution and the exact code site that carries it. A
  later reader who finds the code disagreeing with `requirements.md` is meant to find the reason here.

  - [x] 1.1 Amendment 1 — add a `reopened` Decision_Kind, amending **R20.11** and the Decision_Kind glossary entry
    - The contradiction: R20.11 requires reopening a `rejected` listing to `draft`; R22.1 requires
      exactly one Review_Decision per status change; the glossary closes Decision_Kind at eleven values,
      none of which means "reopened after rejection". `approval_revoked` would claim an approval was
      withdrawn when none existed, which makes the audit trail false
    - Resolution applied here, not in `requirements.md`: a twelfth Decision_Kind, `reopened`
    - Code sites that must carry it, named now so neither is missed: the
      `listing_decisions.kind` CHECK constraint in `017_marketplace.sql` (task 13.1), the
      `DECISION_KINDS` tuple and the `reopen` row of `ACTIONS` in `marketplace.py` (task 14.1)
    - Record the reversal too: if the amendment is refused, the `reopen` entry is removed from
      `ACTIONS` and R20.11 is recorded as not implemented rather than implemented dishonestly
    - _Requirements: R20.11, R22.1, R19.5_

  - [x] 1.2 Amendment 2 — narrow **R8.12** so **R8.8**'s video element can play
    - The contradiction: R8.8 requires an HTML video element sourced from the authenticated attachment
      route; R8.12 requires `Content-Disposition: attachment` on every attachment outside the four image
      types of R8.7, which includes the four video types of R8.8. Chromium and Firefox download such a
      response rather than playing it, so R8.8's element is rendered and inert
    - Resolution applied here, not in `requirements.md`: R8.12 is narrowed to "outside the four image
      types of criterion 7 **and the four video types of criterion 8**". The security property R8.12
      exists for survives without the header for those four types, because the `Content-Type` is taken
      from the server-side allow-list and never from the request, `X-Content-Type-Options: nosniff` is
      sent, and none of `video/mp4`, `video/quicktime`, `video/webm`, `video/x-m4v` is script-executable
      in a browser
    - Code site that must carry it: the attachment route in `chat.py` (task 8.3), which sets the
      disposition from the stored MIME type and sends `nosniff` unconditionally
    - _Requirements: R8.8, R8.12, R8.7, R8.9, R8.10_

  - [x] 1.3 Amendment 3 — re-publishing after attempt exhaustion routes through the `/admin/jobs` retry control, amending the operator path implied by **R26.4**
    - The constraint, which is correct and is not worked around: R26.4 fixes the idempotency key at
      (listing identifier, approved fingerprint), and `jobs.enqueue` returns the *existing* row for a
      known key. Once a publication job has exhausted its attempts, pressing `Publish` again returns the
      dead row and queues nothing. Mixing an attempt counter into the key would let one approval be
      transmitted twice, so the key stays as R26.4 declares it
    - Resolution applied here, not in `requirements.md`: while the derived Publication_State is
      `attempts_exhausted`, the publication control renders as a link to that job at `/admin/jobs`,
      where the existing `POST /jobs/{id}/retry` resets the attempts and re-queues the same payload. The
      only path that legitimately produces a new idempotency key is a fresh approval, which is also the
      only path that should
    - Code sites that must carry it: `publication_state` returning `attempts_exhausted` from the owning
      jobs row (task 19.3) and the listing renderer that turns that state into the `/admin/jobs` link
      with the explanatory sentence (task 20.3)
    - _Requirements: R26.4, R26.8, R26.9, R19.7_

- [x] 2. Add the chat schema as `016_chat.sql`

  - [x] 2.1 Write `growth_api/app/sql/016_chat.sql`
    - Transcribe the DDL from the design's Data Models section without alteration: the two
      `organisations` columns (`chat_ownership_transfer_enabled`, `chat_retention_days`) with 015's
      four-statement add/default/backfill/set-not-null idiom and the
      `organisations_chat_retention_range` CHECK; then `chat_groups`, `chat_group_members`,
      `chat_group_capabilities`, `chat_messages`, `chat_message_revisions`, `chat_attachments`,
      `chat_reactions`, `chat_pins`, `chat_read_positions`, `chat_oversight_reads`
    - Declare every CHECK, UNIQUE and FOREIGN KEY **inline at creation**, not through
      `ALTER TABLE ... ADD CONSTRAINT`: `ADD CONSTRAINT` re-validates every existing row, so
      `CHECK (char_length(body) <= 4000)` written that way would scan all of `chat_messages` on every
      boot
    - Carry the composite foreign keys to `chat_groups (org_id, id)` on every group child, the
      self-referential composite `chat_messages_reply_same_group`, the two unique partial indexes
      (`uq_chat_members_live`, `uq_chat_members_one_owner`), the expression index
      `uq_chat_groups_name` over `active`/`archived` only, and the poll index
      `uq_chat_messages_group_id (group_id, id)`
    - `CREATE EXTENSION IF NOT EXISTS pg_trgm`, then create the two GIN trigram indexes inside the
      `DO $$ ... IF EXISTS (SELECT 1 FROM pg_extension ...) ... END $$` guard, so a cluster whose role
      cannot create the extension still boots with a slower search instead of failing startup
    - Keeps the `test_repo_state.py` invariants: the name matches `^\d{3}_.+\.sql$`, the file contains
      `IF NOT EXISTS`, `015_publishing.sql` is the latest existing file so `016_` is the next number,
      and nothing in `001`–`004` or `docker-compose.yml` is touched
    - _Requirements: R29.1, R29.2, R29.4, R29.13, R1.2, R1.4, R1.5, R2.3, R3.1, R3.2, R3.3, R3.5, R5.3, R7.2, R8.5, R8.6, R9.2, R9.6, R9.7, R9.11, R11.1, R13.2, R16.1, R16.3, R16.6, R4.2, R4.3_

  - [x] 2.2 Extend `scripts/check_migrations.py` and verify double application
    - Add the ten chat table names to `INTERESTING` and
      `("organisations", "chat_ownership_transfer_enabled")` and
      `("organisations", "chat_retention_days")` to `INTERESTING_COLUMNS`. The column checks are by
      name because an `ADD COLUMN IF NOT EXISTS` that silently did nothing is the failure mode they
      guard
    - Verify with `python scripts/check_migrations.py`, not the suite: the script applies every
      migration **twice**, which is the second claim R29.2 makes and the one that `migrate.run()`
      exercises on every startup. First application succeeding is not evidence
    - Probe the refusals the design records as verified, so the file is known to refuse what it must: a
      second live owner, a duplicate live membership, a case-folded duplicate name, a child row whose
      `org_id` disagrees with its parent's, a `deleted` status with no timestamp, an 81-character name,
      a 4,001-character body, a 9-character moderation reason, a sixth attachment, a repeated reaction,
      and a retention value of 7 days
    - _Requirements: R29.1, R29.2, R29.4_

  - [ ]* 2.3 Write the migration idempotency property test
    - **Property 32: Applying the migrations again changes nothing**
    - `tests/test_prop_migrations_apply_twice.py`. Generate chat rows, call `migrate.run()` between 1
      and 3 times, and assert the catalogue of tables, columns, constraints and indexes after the last
      call equals the catalogue after the first and that no application row changed
    - `max_examples=10` with the reason in the docstring: each example is a full `migrate.run()`
    - **Validates: Requirements 29.1, 29.2, 29.13**
    - _Requirements: R29.1, R29.2, R29.13_

- [x] 3. Build the chat rule core as pure functions

  - [x] 3.1 Create `growth_api/app/chat.py` with the permission table and the configuration
    - `GROUP_ROLES`, `CAPABILITIES`, `CAPABILITY_LABEL`, the frozen `GroupAction` dataclass and the
      `GROUP_ACTIONS` table exactly as the design declares it, including the `owner_only`,
      `platform_owner`, `statuses`, `min_rank` and `status_hint` fields. The table is the only place an
      authorisation rule is written
    - The frozen `Decision(ok, status, message)` record. It carries the status because chat mandates
      four different ones for four refusals of the same action — 404 for a non-member (R3.18), 403 for a
      missing capability (R3.7), 409 for an archived group (R5.4), 409 for the member cap (R2.7)
    - The configuration constants and the frozen `Policy` record with `policy(org_id)` in
      `publishing.policy`'s shape: a missing organisation row falls back to the strictest value, so
      `ownership_transfer` is false and retention is 365
    - Add an empty `APIRouter` so the module is importable and mountable from the first task, but do
      **not** wire it into `main.py` yet; that is task 11.1
    - _Requirements: R3.1, R3.3, R3.4, R3.9, R3.12, R5.4, R6.8, R9.6, R15.8, R16.5, R2.7, R9.12, R8.5_

  - [x] 3.2 Implement `capabilities_of`, `check_group_action`, `available_group_actions` and the body-masking pair
    - `capabilities_of` derives the set from the group role and the recorded grant for that group alone.
      Platform rank is not an input to the derivation; the parameter exists only so the Platform_Owner
      oversight set is answered by the same function
    - `check_group_action` refuses in the fixed order the design declares — tenant, platform-owner
      actions, live membership, group status, owner-reserved, the transfer policy flag, the capability,
      then the action-specific preconditions — because more than one can be true and only one message
      helps
    - `available_group_actions` derives the renderable set by calling `check_group_action` for every key
      in `GROUP_ACTIONS`, never from a parallel rule set, so a control cannot appear for an action the
      handler refuses
    - `BODY_SQL` and its Python twin `visible_body`, declared next to each other as
      `tasks.OVERDUE_SQL`/`is_overdue` are, plus `may_read_removed(group, membership, user)`
    - _Requirements: R3.3, R3.4, R3.7, R3.8, R3.9, R3.11, R3.14, R3.15, R3.16, R3.18, R2.7, R2.9, R5.4, R5.5, R6.2, R6.7, R6.9, R6.10, R7.2, R7.6, R9.12, R9.13, R14.3, R16.7_

  - [ ]* 3.3 Write the capability matrix property test
    - **Property 2: A capability answer depends on the group alone, never on platform rank**
    - `tests/test_prop_chat_capabilities.py`, pure, no database, `max_examples=300`. Generate a group, a
      membership with any role and any capability subset, a platform rank from 1 to 5 and an action key;
      assert `ok` exactly when the required capability is present, and that the answer is unchanged when
      only the platform rank moves, except for the `platform_owner` actions
    - Assert on `(ok, status, message)` together, so a refusal that is right for the wrong reason fails
    - **Validates: Requirements 3.3, 3.4, 3.7, 3.9, 3.14, 1.8, 6.7, 7.5, 9.13**
    - _Requirements: R3.3, R3.4, R3.7, R3.9, R3.14, R1.8, R6.7, R7.5, R9.13_

  - [ ]* 3.4 Write the author window property test
    - **Property 8: An author window is a total function of author, elapsed time and configuration**
    - `tests/test_prop_chat_author_window.py`, pure, `max_examples=300`. Generate a message, an acting
      user, an elapsed time and a window from 0 to 86,400 seconds; assert the edit or delete is
      permitted exactly when the actor is the author and the elapsed time is within the window, that 0
      permits nothing, and that every refusal names the window in whole minutes or states that the
      operation is disabled
    - **Validates: Requirements 6.1, 6.2, 6.5, 6.8, 6.9, 6.10**
    - _Requirements: R6.1, R6.2, R6.5, R6.8, R6.9, R6.10_

- [ ] 4. Implement the chat read layer

  - [~] 4.1 Implement `membership`, `get_group`, `require_group`, `list_groups` and `oversight_groups`
    - `membership(group_id, user_id, org_id)` resolves the group, this user's membership and this
      user's capabilities in **one** statement, with a `LEFT JOIN` rather than an inner one so a
      non-member still resolves the group — which is what lets a Platform_Owner oversight read be told
      apart from a stranger's probe, with `m.user_id IS NULL` becoming the 404
    - `require_group(group_id, user, action, **ctx)` resolves, checks and returns the rows so no handler
      reads them again. At most two statements
    - `list_groups` renders name, live member count, newest message timestamp and unread count;
      `oversight_groups` adds `deleted` groups, the message count and the owner display name for the
      Platform_Owner
    - **Trap:** psycopg binds `%s` in SQL text order, and `BODY_SQL` carries one in the SELECT list, so
      the `may_read_removed` boolean binds **before** the WHERE parameters. Getting the order wrong
      raises nothing and silently binds the wrong value; this exact bug shipped in `tasks.list_tasks`
    - _Requirements: R1.9, R1.10, R4.1, R14.1, R14.4, R3.18, R14.3_

  - [~] 4.2 Implement the message, thread, pin and read-position reads
    - `messages_page` (100 per page, `id < %s ORDER BY id DESC`, R5.7 ordering restored for render),
      `messages_since` (the poll batch, at most 200, `id > %s ORDER BY m.id`), `thread`,
      `thread_counts`, `pins`, `member_list`, `read_positions`, `reader_counts`, `unread_counts`,
      `unread_total`, `oversight_summary`
    - Attachments and reaction counts arrive as correlated subqueries inside the message read, not as a
      second round trip: `db.q` is a connection per statement, so an N+1 over a 200-message batch would
      be 200 connections
    - `unread_total` counts only the Session_Org's groups, and the per-message reader count is derived
      from the read-position set rather than from per-message receipt rows (A4), so the badge and the
      receipts cannot disagree
    - _Requirements: R5.7, R5.8, R9.3, R9.4, R9.11, R2.10, R11.3, R11.4, R11.6, R11.7, R11.9, R4.3, R10.3, R10.8, R14.4_

  - [~] 4.3 Create `tests/test_chat.py` and `tests/chat_strategies.py`, with the read tests
    - Copy the fixture shape from `tests/test_tasks.py` verbatim rather than inventing a second idiom:
      a session-scoped autouse `migrated` fixture calling `migrate.run()`; an autouse `clean` fixture
      truncating the ten chat tables plus `notifications`, `notification_preferences`, `jobs`,
      `audit_log`, `users` with `RESTART IDENTITY CASCADE` and then
      `DELETE FROM organisations WHERE id > 1`; a `user(email, role, org_id, name)` helper returning a
      row shaped like `auth.session_user` including `org_id`; and `acting(u)` setting
      `auth.CURRENT_USER`
    - `acting` is not optional: `auth.audit` reads the actor from that contextvar, which `require_role`
      sets on the request path and nothing sets when a test calls `chat.post_message` directly. Without
      it every audit assertion in R16.10 passes vacuously against a NULL actor
    - `tests/chat_strategies.py` in the shape of `tests/nav_strategies.py`: `group_world()`,
      `membership_ops()`, `message_bodies()`, `poll_interleavings()`
    - Organise the example tests by the question each group answers, as `test_tasks.py` does, not by
      function
    - Verify with `pytest tests/test_chat.py`, not the whole suite
    - _Requirements: R1.9, R1.10, R2.10, R4.1, R4.3, R5.7, R5.8, R11.3, R11.4_

  - [ ]* 4.4 Write the body masking property test
    - **Property 7: A masked body reaches no reader outside its permitted set**
    - `tests/test_prop_chat_body_masking.py`. Assert that a deleted or purged body is absent from every
      rendered page, update fragment and search result for every viewer including the group owner and
      the platform owner; that a moderated body is present for exactly the group owner, the removing
      administrator and a platform owner; and that `BODY_SQL` and `visible_body` return the same answer
      for every generated input
    - **Validates: Requirements 6.6, 7.1, 7.6, 7.7, 13.3, 16.7**
    - _Requirements: R6.6, R7.1, R7.6, R7.7, R13.3, R16.7_

- [ ] 5. Implement the chat group writes

  - [~] 5.1 Implement `create_group`, `update_group_settings` and the membership writes
    - `create_group` enforces the 1-to-80-character trimmed name, the 500-character description and the
      `editor` rank floor, and writes the group, the owner membership, the four owner capability rows
      and the audit row in one `db.tx()`
    - `add_member` restricts the candidate set to active users of the Session_Org, notifies in category
      `chat`, audits, and refuses above 200 live members with 409; `remove_member` sets `ended_at` and
      retains every message that user posted; `leave_group` refuses a Group_Owner who is not the last
      live member with 409 naming transfer and the Platform_Owner reassignment as the two ways forward
    - The duplicate-name 409 comes from catching `UniqueViolation` on `uq_chat_groups_name` by
      constraint name and translating it into R1.4's sentence, never from a read-then-insert check that
      passes twice under concurrency, and never as a 500
    - _Requirements: R1.1, R1.2, R1.3, R1.4, R1.5, R1.6, R1.7, R1.8, R2.1, R2.2, R2.3, R2.4, R2.5, R2.6, R2.7, R2.8, R2.9, R16.10, R29.14_

  - [~] 5.2 Implement the role, capability, ownership and status writes
    - `appoint_administrator`, `set_capabilities` (replacing the recorded subset with exactly the
      submitted one, and demoting to `member` when the subset is emptied), `transfer_ownership`,
      `reassign_owner`, `set_group_status`, `restore_group`, `record_oversight_read`
    - `set_owner(c, ...)` takes a connection and is the **only** writer of ownership, so every caller
      writes the new owner, the previous owner's demotion to `administrator` with all four
      capabilities, the capability rows and the audit row in one transaction. Two writers of an
      "exactly one owner" rule is how a group ends up with two
    - `record_oversight_read` writes the `chat_oversight_read` audit row through `auth.audit` **and**
      the `chat_oversight_reads` projection row in the same transaction, before any content is
      rendered. The projection exists because deriving a member-visible disclosure count by
      pattern-matching an audit `target` string would make the audit message format load-bearing for
      that number
    - `restore_group` is refused once `purged_at` is set: "deleted and recoverable" and "deleted and
      purged" are different answers to a Platform_Owner asking to restore
    - _Requirements: R3.5, R3.6, R3.10, R3.11, R3.13, R3.16, R3.17, R4.2, R4.4, R4.5, R4.6, R4.7, R4.8, R16.1, R16.2, R16.3, R16.10, R29.14_

  - [ ]* 5.3 Write the single-owner property test
    - **Property 1: A group always has exactly one owner**
    - `tests/test_prop_chat_single_owner.py`, stateful: generate an operation list over add, remove,
      leave, appoint, revoke, transfer, reassign, archive, delete and restore, and assert the invariant
      **after every step** rather than at the end, so the shrinker reports the shortest sequence that
      breaks it. "Two owners" is never a single transition's fault, which is the whole value here
    - Assert both halves: exactly one live membership with role `owner`, and `chat_groups.owner_user_id`
      naming that member
    - **Validates: Requirements 3.2, 3.13, 2.9, 3.16, 3.17, 4.4**
    - _Requirements: R3.2, R3.13, R2.9, R3.16, R3.17, R4.4_

  - [ ]* 5.4 Write the group write example tests
    - Extend `tests/test_chat.py`: the 1-to-80 name bound with the submitted length in the message, the
      case-folded duplicate refusal, a deleted group's name becoming reusable, the 200-member cap, the
      re-added member reading the full history (A11), the capability grant and revocation paths, the
      transfer refusal while `chat_ownership_transfer_enabled` is false, and the oversight disclosure
      count appearing on the group information screen
    - Snapshot the five row sets before each refused request and compare afterwards, rather than
      asserting on one field: R3.7, R3.8 and R3.16 all say "and SHALL leave X unchanged", and a handler
      that refuses *after* writing is what this catches
    - _Requirements: R1.2, R1.4, R2.6, R2.7, R3.7, R3.8, R3.11, R3.16, R4.3, R16.1, R16.2_

- [ ] 6. Implement messages, attachments and interactions

  - [~] 6.1 Implement `post_message` with attachments and reply references
    - The first statement of the transaction is
      `SELECT id FROM chat_groups WHERE id = %s AND org_id = %s FOR UPDATE`. This is what makes the id
      cursor sound: `BIGSERIAL` allocates before commit, so without serialising inserts per group two
      concurrent inserts can commit out of id order and a reader that advanced past the higher id would
      never see the lower one. The same lock is already needed for the 200-member and 20-pin caps
    - Store each upload through `storage.save_stream` with a derived key, the extension allow-list
      corroborated against the file signature and the streaming size cap; record filename, MIME from
      `storage.check_type` (never from the request), byte length, SHA-256 and the storage key; cap at 5
      per message
    - Resolve mentions through `notify.mentioned_user_ids(body, org_id)` and return
      `{"message": row, "hints": [...]}` so a mention of an active non-member produces a rendered hint
      rather than a silently swallowed token
    - On the rollback path, make a best-effort `storage.delete` of any object already written. The
      residual exposure — an object with no row, which the row-scanning retention sweep will never
      find — is real and bounded by R15.3's ten uploads per ten minutes
    - _Requirements: R5.1, R5.2, R5.3, R5.4, R5.5, R8.1, R8.2, R8.3, R8.4, R8.5, R8.6, R9.1, R9.2, R14.10, R29.9, R29.14_

  - [~] 6.2 Implement `edit_message`, `delete_message` and `moderate_message`
    - `edit_message` appends a `chat_message_revisions` row holding the previous body, the editor and
      the timestamp, and stamps `edited_at`
    - `delete_message` sets `deleted_at`/`deleted_by` and empties `body` in the same statement:
      retaining text no reader may see would be storing data with no reader
    - `moderate_message` sets `removed_at`/`removed_by`/`removal_reason`, keeps the body for the three
      readers R7.6 names, notifies the author with the reason, and audits. The `>= 10`-character reason
      is checked in Python for the 400 message and held by the column CHECK so no other writer can
      bypass it
    - _Requirements: R6.1, R6.2, R6.3, R6.4, R6.5, R6.6, R6.7, R7.1, R7.2, R7.3, R7.4, R7.5, R7.6, R7.7, R16.11, R29.14_

  - [~] 6.3 Implement `toggle_reaction`, `set_pin` and `advance_read_position`
    - `toggle_reaction` is a DELETE-or-INSERT against the `(message_id, user_id, reaction_key)` primary
      key, so two simultaneous taps cannot leave two rows; a key outside the six is a 400 naming the
      accepted values
    - `set_pin` refuses above 20 pins with 409 inside the transaction that holds the group row lock, so
      two concurrent pins cannot both see 19
    - `advance_read_position` upserts with
      `last_read_message_id = GREATEST(excluded..., existing...)`. R11.2 says advance; without
      `GREATEST` a stale tab's page load moves the position backwards and resurrects read messages as
      unread
    - _Requirements: R9.6, R9.7, R9.8, R9.9, R9.10, R9.11, R9.12, R9.13, R11.1, R11.2, R5.4_

  - [ ]* 6.4 Write the revision chain property test
    - **Property 9: The revision chain reconstructs every body a message ever had**
    - `tests/test_prop_chat_revisions.py`. Generate an edit sequence; assert the revision count equals
      the accepted edit count and that replaying the revision bodies oldest-first followed by the
      current body yields exactly the sequence of bodies held, each with its editor and timestamp
    - **Validates: Requirements 6.3, 6.4**
    - _Requirements: R6.3, R6.4_

  - [ ]* 6.5 Write the reaction parity property test
    - **Property 10: Reaction state is the parity of its toggles**
    - `tests/test_prop_chat_reactions.py`, stateful over a generated submission sequence. Assert a
      reaction is recorded exactly when its triple was submitted an odd number of times, that no triple
      is recorded twice, that an unknown key is a 400 that changes nothing, and that every rendered
      count equals the number of distinct users holding that key
    - **Validates: Requirements 9.6, 9.7, 9.8, 9.9, 9.10**
    - _Requirements: R9.6, R9.7, R9.8, R9.9, R9.10_

  - [ ]* 6.6 Write the thread reachability property test
    - **Property 11: A thread is exactly the reply-chain reachable set**
    - `tests/test_prop_chat_threads.py`. Generate a forest of messages and references of any depth;
      assert the thread is exactly the reachable set ordered by timestamp ascending, the rendered count
      equals the set size excluding the root, a reply whose parent is deleted, moderated or purged stays
      readable with a placeholder, and a reference outside the group is refused **both** by the handler
      and by the `chat_messages_reply_same_group` constraint
    - **Validates: Requirements 9.1, 9.2, 9.3, 9.4, 9.5**
    - _Requirements: R9.1, R9.2, R9.3, R9.4, R9.5_

  - [ ]* 6.7 Write the read position property test
    - **Property 6: Read positions are monotonic and unread counts follow from them**
    - `tests/test_prop_chat_read_positions.py`. Generate views, posts and stale re-opens; assert each
      stored position is the running maximum of every position ever submitted, that the unread count is
      the number of higher-id messages not authored by that member, and that the badge is the sum over
      that member's live groups in the Session_Org alone
    - **Validates: Requirements 11.1, 11.2, 11.3, 11.4, 11.6, 11.7, 11.9**
    - _Requirements: R11.1, R11.2, R11.3, R11.4, R11.6, R11.7, R11.9_

  - [ ]* 6.8 Write the count cap property test
    - **Property 12: No count cap is ever exceeded**
    - `tests/test_prop_count_caps.py`, parameterised over the caps. Cover the three chat caps here — 200
      live members, 5 attachments per message, 20 pins per group — including two additions submitted
      concurrently at the cap, and assert each refusal is a 409 (400 for the attachment cap) naming the
      cap. Task 16.7 extends this same file with the 10-document listing cap
    - **Validates: Requirements 2.7, 8.5, 9.12, 17.7, 17.8**
    - _Requirements: R2.7, R8.5, R9.12_

  - [ ]* 6.9 Write the atomic multi-row write property test
    - **Property 31: A failure inside a multi-row write leaves no trace of it**
    - `tests/test_prop_atomic_writes.py`. Inject a failure at each point inside a group creation, an
      ownership change and a message post with attachments and mentions, and assert no row written by
      that operation survives in any of its tables. Task 18.6 extends this file with the marketplace
      status change and bulk decision
    - **Validates: Requirements 29.14**
    - _Requirements: R29.14_

  - [ ]* 6.10 Write the message and attachment example tests
    - Extend `tests/test_chat.py`: the empty-body-with-no-attachment refusal with R5.2's exact
      sentence, the 4,000-character bound naming the submitted length, posting into an `archived` group
      refused with 409, the three masking paths and their placeholders, the moderated body visible to
      exactly the three permitted readers, an attachment rejected by extension (415), by signature
      mismatch (415) and by size (413) each leaving no stored object, and a non-member's attachment
      request answered with `No such file.`
    - _Requirements: R5.2, R5.3, R5.4, R6.6, R7.1, R7.6, R8.2, R8.3, R8.4, R8.11_

- [ ] 7. Implement the chat rate limits

  - [~] 7.1 Implement `LIMITS` and `check_limit`
    - The six limits of R15.1 to R15.6, each read from its own environment variable whose default equals
      the value the requirement states
    - Each limit is one indexed count over `chat_messages`, `chat_attachments`, `chat_groups` or
      `chat_group_members` — no counter table, so a restart loses nothing and R30.8's "derive at
      request time" holds. `chat_group_members.added_by`/`added_at` exist for exactly this
    - Count against the acting user and the Session_Org, never the client IP, and apply to every
      platform rank including `owner`
    - R15.9's "at most one audit row per user, limit and hour" is a read-then-write through `auth.audit`
      because R29.10 requires that writer, so two simultaneous refusals can produce two rows in one
      hour. One extra audit row is the right direction for that race to fail in, and the docstring says
      so
    - _Requirements: R15.1, R15.2, R15.3, R15.4, R15.5, R15.6, R15.7, R15.8, R15.9, R15.10, R30.8_

  - [ ]* 7.2 Write the rate limit property test
    - **Property 13: A rate limit admits exactly the events inside its window**
    - `tests/test_prop_chat_rate_limits.py`, stateful over a generated sequence of timestamped actions.
      Assert the action is accepted exactly while the in-window count is below the threshold, that every
      refusal is a 429 naming a positive whole-second delay, that a refused action writes no message,
      attachment, group or membership row, that the verdicts are unchanged by the client address, and
      that they are identical for every platform rank including `owner`
    - **Validates: Requirements 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7, 15.8, 15.10**
    - _Requirements: R15.1, R15.2, R15.3, R15.4, R15.5, R15.6, R15.7, R15.8, R15.10_

- [ ] 8. Add the chat routes, the poll endpoint and the renderers

  - [~] 8.1 Add the chat read routes
    - `GET /admin/chat`, `GET /admin/chat/new`, `GET /admin/chat/{id}`,
      `GET /admin/chat/{id}/thread/{mid}`, and the `GET`/`POST` oversight routes at
      `/admin/chat/oversight`, `/admin/chat/oversight/{id}`, `/oversight/{id}/owner`,
      `/oversight/{id}/restore`
    - Every handler is a plain `def`, **never** `async def`. `db` is blocking psycopg: FastAPI runs a
      sync handler in the anyio worker threadpool and an `async def` handler on the event loop, so an
      `async def` handler would block the single worker's loop for the duration of its queries and
      serialise every other request behind it
    - No read path opens a `tx()`. Reads take `q`/`one`, so a reader holds a connection for one
      statement and no longer
    - Guard every route with `auth.require_role("viewer")`, the creation route with `"editor"` and the
      oversight routes with `"owner"`. The unauthenticated behaviours of R14.5 and R14.6 are exactly
      what `require_role` already does, so they need no new code
    - Hold the group view to the design's nine-statement budget
    - _Requirements: R1.9, R1.10, R4.1, R4.2, R4.6, R4.7, R4.8, R5.6, R5.7, R5.8, R9.3, R9.4, R11.5, R14.5, R14.6, R14.7, R14.8, R14.9, R30.1, R30.6, R30.7_

  - [~] 8.2 Add `GET /admin/chat/{id}/updates` — the two-statement poll
    - Returns an **HTML fragment**, not JSON, produced by the same `_render_message()` the full page
      uses: the no-script path and the polling path must render identically or they drift, and R30.5
      requires every body, name and file name escaped before it enters the response — with JSON the
      escaping would have to happen in the browser, which is where `ui.esc` is not
    - The cursor is an exclusive lower bound on `chat_messages.id`, travelling back in the
      `data-last-id` attribute on the fragment root rather than in a header a proxy could strip.
      `Cache-Control: no-store`
    - **Exactly two statements**: the authorisation read, then the batch. Re-check live membership and
      the Session_Org at request time on every poll, and exclude every message of every group the
      requester is not a live member of
    - _Requirements: R10.2, R10.3, R10.7, R10.8, R14.7, R30.5_

  - [~] 8.3 Add the attachment route — **amendment 2 (task 1.2) is applied here**
    - `GET /admin/chat/{id}/attachment/{aid}` re-checks at request time that the requester is a live
      member of the attachment's group and that the attachment's organisation equals the Session_Org;
      a non-member gets 404 and `No such file.`
    - Serve `Content-Type` from the stored MIME value, which came from the server-side allow-list and
      never from the request, and send `X-Content-Type-Options: nosniff` on every response
    - Per amendment 2, send `Content-Disposition: attachment` for every stored MIME type **outside**
      the four image types of R8.7 and the four video types of R8.8, so R8.8's video element plays
      instead of downloading. The two compensating controls above are what keep R8.12's security
      property intact for those four types
    - _Requirements: R8.7, R8.8, R8.9, R8.10, R8.11, R8.12, R14.10_

  - [~] 8.4 Add the chat write routes
    - `POST` routes for messages, edit, delete, moderate, react, pin, members, member removal, leave,
      role and capability changes, settings, status and transfer. Every one is a plain HTML
      `<form method=post>` target that redirects back with 303, carrying any hints from
      `post_message` in the flash parameter
    - Each handler calls `require_group` and then the write function; none re-derives a permission
      answer, and none chooses its own refusal status — `check_group_action` owns both the status and
      the sentence
    - Translate `UniqueViolation` per constraint name into the requirement's sentence for
      `uq_chat_groups_name`, `uq_chat_members_live`, `uq_chat_members_one_owner` and `uq_chat_pins`.
      Leave a CHECK violation as a 500, deliberately: every CHECK mirrors a Python bound that refuses
      first, so a CHECK violation means the two disagree, which is a bug
    - _Requirements: R1.7, R2.3, R2.4, R2.8, R3.5, R3.6, R3.10, R3.17, R5.1, R6.1, R6.5, R7.1, R9.6, R9.11, R14.8, R16.1, R16.3, R30.3_

  - [~] 8.5 Add the chat renderers and the inline update script
    - Render through `ui.admin_page` inside the existing admin layout, with every timestamp in
      `DISPLAY_TZ` and every person-supplied value escaped through `ui.esc`
    - Render exactly the controls `available_group_actions` returns for that viewer and omit every
      other, so a control cannot exist for an action the handler refuses
    - The inline `<script>` is the whole client: a fetch chain at
      `Math.max(1000, 1250 - elapsed)` so the gap between server receipt timestamps stays inside
      R10.2's 1-to-2-second band; a 10-second `AbortController`; a three-consecutive-failure stop that
      leaves every rendered message in the DOM and renders `Refresh`; a 600-second idle stop rendering
      `Resume updates`, with `pointerdown`, `keydown`, `scroll`, `focus` and the submit handler
      refreshing the activity stamp; and a resume that restarts from the cursor held at the stop
    - Render `<a class="btn" href="/admin/chat/{id}">Reload this group</a>` **unconditionally**, so it
      is the visible path when the script does not run and a harmless duplicate when it does
    - Render the retention horizon and the 30-day deletion grace period on every group information
      screen, together with the oversight read disclosure
    - _Requirements: R3.15, R5.6, R10.5, R10.6, R10.10, R10.11, R11.5, R11.8, R16.12, R30.1, R30.2, R30.3, R30.5, R30.6, R30.7_

  - [ ]* 8.6 Write the rendered-control property test
    - **Property 3: No control is rendered for an action the handler would refuse**
    - `tests/test_prop_chat_controls.py`. Generate a group status, membership, capability subset and
      platform rank; assert the set of action keys appearing as submittable controls in the rendered
      group view equals what `available_group_actions` returns, and that every one is accepted by
      `check_group_action` for that same viewer
    - **Validates: Requirements 3.15, 1.7, 23.4**
    - _Requirements: R3.15, R1.7_

  - [ ]* 8.7 Write the reachability property test
    - **Property 4: Reachability equals live membership, by every path**
    - `tests/test_prop_chat_reachability.py`, with the access path as a generated dimension over the
      group, its messages, its attachments, its threads, its incremental updates and a search
      restricted to it. Assert each is readable exactly when the user holds a live membership in the
      Session_Org, and that every other combination — an ended membership, another organisation's
      user, every platform rank from 1 to 4 — gets 404 with `No such group.` or `No such file.`, with
      the R4 oversight set as the only exception
    - **Validates: Requirements 1.9, 2.5, 3.18, 5.5, 8.10, 8.11, 10.7, 13.1, 13.8, 14.3**
    - _Requirements: R1.9, R2.5, R3.18, R5.5, R8.10, R8.11, R10.7, R13.1, R13.8, R14.3_

  - [ ]* 8.8 Write the poll cursor property test
    - **Property 5: A poll cursor returns every message exactly once**
    - `tests/test_prop_chat_poll_cursor.py`, driven by `poll_interleavings()`. Assert that for each
      viewer the concatenation of its batches is strictly increasing in message id, contains no id
      twice, and once caught up equals exactly the set posted to that group — including messages posted
      while that viewer's updates were stopped and resumed from a held cursor
    - **Validates: Requirements 10.8, 10.10, 5.7**
    - _Requirements: R10.8, R10.10, R5.7_

  - [ ]* 8.9 Write the escaping property test
    - **Property 28: Every value from a person is escaped before it enters a response**
    - `tests/test_prop_output_escaping.py`, over an alphabet seeded with `<`, `>`, `&`, `"`, `'` and
      non-ASCII code points. Cover group names, descriptions, message bodies, member display names and
      attachment file names here, on every chat page **and in the update fragment**. Task 20.4 extends
      this file with listing field values and decision notes
    - **Validates: Requirements 30.5, 8.9, 17.10, 22.5**
    - _Requirements: R30.5, R8.9_

  - [ ]* 8.10 Write the poll budget, held-connection and transport assertions
    - `tests/test_chat_poll.py`, three assertions that are not properties:
    - A statement-count assertion that the poll handler calls `db.q`/`db.one` **exactly twice**
    - The R10.9 integration check: drive K poll cycles, sleep past the interval, then from a second
      connection
      `SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()`
      and assert zero
    - A source assertion that `chat.py` contains no `LISTEN`, `NOTIFY`, `StreamingResponse` or
      `EventSourceResponse` token. Cheap, and it fails the day somebody adds an event stream for the
      best of reasons
    - _Requirements: R10.2, R10.9_

  - [ ]* 8.11 Write the route guard and inline-script example tests
    - Extend `tests/test_chat.py`: walk `chat.router` and assert every route carries `require_role` at
      the expected floor — a new route added without a guard fails this, which is the point
    - Assert the served page contains the 600-second idle threshold, the three-failure counter, the
      10-second abort, the `Resume updates` and `Refresh` labels and the unconditional reload control.
      The behaviour itself is a manual check with no browser in this suite, and the docstring says so
      rather than letting a passing test imply otherwise
    - _Requirements: R10.5, R10.6, R10.11, R14.7, R30.2, R30.3_

- [ ] 9. Implement chat search

  - [~] 9.1 Implement `search_messages` and the search route
    - One parameterised statement with the membership predicate as a subquery, so the tenant rule and
      the group-membership rule cannot be forgotten at a call site; exclude deleted, moderated and
      purged bodies; 50 results per page with a next-page control; a 200-character excerpt
    - Escape the needle with `tasks._like_escape`'s rule and `ESCAPE '\'` so a typed `%` is searched
      for rather than interpreted — a `%` typed into the task search once matched every task
    - **Trap:** any literal percent in the SQL text itself must be written `%%`, because `db.q` always
      passes a params tuple and psycopg therefore always parses placeholders
    - A query below 2 characters is a 400 naming the minimum; a group filter naming a group the
      requester is not a live member of is a 404 and `No such group.`
    - Record the honest limit in the function docstring: a trigram index needs three characters and
      R13.9 sets the minimum at two, so a two-character query runs without index support and R13.4's
      p95 is not reachable for it. The `LIMIT 50` lets PostgreSQL stop early when matches are common
    - _Requirements: R13.1, R13.2, R13.3, R13.5, R13.6, R13.7, R13.8, R13.9, R14.4_

  - [ ]* 9.2 Write the paging property test
    - **Property 15: Paging a history or a result set loses and repeats nothing**
    - `tests/test_prop_chat_paging.py`. Walk the pages of a generated message history and a generated
      search result set through the rendered paging controls; assert each row appears exactly once in
      the declared order, that the concatenation equals the full ordered set, that no page exceeds its
      limit (100 messages, 200 update rows, 50 search results), and that every excerpt is at most 200
      characters and contains the matched text case-insensitively
    - **Validates: Requirements 5.7, 5.8, 10.3, 13.1, 13.5, 13.6**
    - _Requirements: R5.7, R5.8, R10.3, R13.1, R13.5, R13.6_

  - [ ]* 9.3 Write the search example tests
    - Extend `tests/test_chat.py`: a literal `%` in the query matching only messages containing a
      percent, a match on an attachment file name, a purged message absent from results, the
      2-character refusal, and a group filter naming a non-member group answered with 404
    - _Requirements: R13.2, R13.3, R13.7, R13.8, R13.9_

- [ ] 10. Implement chat notifications and the background work

  - [~] 10.1 Implement the six chat notification kinds
    - `chat_mention`, `chat_broadcast`, `chat_activity`, `chat_added`, `chat_moderated`,
      `chat_ownership`, each through `notify.notify` in the existing `chat` category with the
      `dedupe_key` the design declares — naming the fact, not the attempt, so repeated processing of one
      message creates at most one notification per recipient per kind
    - `@all` from a plain member renders as plain text with a hint naming the Group_Owner and
      Group_Administrator as the holders of that authority, and creates no `chat_broadcast`
    - Assemble every chat notification `title` and `body` from the group name, the author display name
      and a count only. There must be no code path that puts message text into either, because
      `notify._send_email` sends exactly those two fields and A12 keeps conversation content away from
      the mail provider
    - Add no notification category: `chat` already exists
    - _Requirements: R12.1, R12.2, R12.3, R12.4, R12.5, R12.6, R12.8, R12.9, R12.10, R12.11, R2.3, R3.13, R4.4, R7.3, R29.8_

  - [~] 10.2 Implement `retention_sweep_job`, `activity_digest_job` and `seed_chat_jobs`
    - Register both through `jobs.handler`; add no scheduler and no worker process. The existing
      `POST /jobs/run` tick reaches them
    - The sweep purges message bodies, revision bodies and attachment objects past the organisation's
      horizon, and purges groups deleted longer ago than the 30-day grace period, retaining every
      message row with its purge marker and writing one audit row per affected group recording the
      horizon, the count and the run timestamp
    - The sweep must be idempotent: a second run over an unchanged horizon purges nothing further and
      produces the same row set. A storage object already absent counts as already purged — logged at
      debug, with `purged_at` still set, because an object that is gone is the state the sweep was
      trying to reach
    - `seed_chat_jobs` uses one dated idempotency key per day
    - **Trap:** do not build the dedupe key with a `%s` strftime code. That code is a platform
      extension absent on Windows and raises `Invalid format string`; the task deadline dedupe key hit
      exactly this
    - _Requirements: R16.4, R16.7, R16.8, R16.9, R16.10, R12.7, R29.7_

  - [ ]* 10.3 Write the notification audience property test
    - **Property 16: A notification audience is derived, and a repeat never doubles it**
    - `tests/test_prop_notification_audience.py`. Generate bodies mixing live members, active
      non-members, other-organisation users, the author and `@all`; assert the notified set is exactly
      the mentioned live members minus the author, plus every live member minus the author when the
      poster is the owner or an administrator and the body carries `@all`; that an active non-member
      produces a hint and no row; that re-running the step any number of times leaves at most one row
      per recipient per kind; and that a member with both channels off receives nothing. Task 21.2
      extends this file with R28.1 and R28.2
    - **Validates: Requirements 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.11, 28.1, 28.2**
    - _Requirements: R12.1, R12.2, R12.3, R12.4, R12.5, R12.6, R12.7, R12.11_

  - [ ]* 10.4 Write the retention sweep property test
    - **Property 14: The retention sweep purges exactly the aged set and is idempotent**
    - `tests/test_prop_chat_retention.py`, `max_examples=25` with the reason in the docstring: each
      example seeds a retention corpus. Generate message ages, a horizon from 30 to 3,650 days and
      deleted groups with various deletion ages; assert one run purges exactly the aged set, every
      message row survives with its marker, a second run over an unchanged horizon purges nothing
      further and leaves an identical row set, and one audit row per affected group records the horizon,
      the count and the timestamp
    - **Validates: Requirements 16.4, 16.7, 16.8, 16.9, 7.7**
    - _Requirements: R16.4, R16.7, R16.8, R16.9, R7.7_

  - [ ]* 10.5 Write the leakage property test
    - **Property 29: No secret and no message body reaches a sink that should not hold it**
    - `tests/test_prop_no_leakage.py`, parameterised by (secret source, sink). Generate message bodies
      and assert no notification title or body, no audit row, no job error, no rendered page and no log
      record contains a substring of the body. Task 19.6 extends this file with the publication
      credentials and `SAAS_READONLY_DSN`
    - **Validates: Requirements 12.8, 16.11, 26.12, 28.10**
    - _Requirements: R12.8, R16.11_

- [ ] 11. Wire chat into the application

  Each of the four edits below has already been forgotten once in this session and was caught only by
  a test. None of them is an assumption any other task may make; each is its own sub-task.

  - [~] 11.1 Include `chat.router` in `growth_api/app/main.py`
    - A router that is not included serves nothing, and every property test that drives an HTTP route
      fails with a 404 that looks like a routing bug rather than a missing line
    - Add the `include_router` call alongside the existing fourteen, after `publishing.router`
    - _Requirements: R14.7, R30.1, R30.6_

  - [~] 11.2 Add `"chat"` to `jobs._HANDLER_MODULES`
    - The tuple is currently `("notify", "tasks", "media", "publishing", "video")` and it is the only
      place handler modules are imported, so a module absent from it registers no handler and the
      retention sweep and the activity digest never run. `jobs.run_one` reports an unregistered kind at
      `/admin/jobs`, which is the detection mechanism for forgetting this line
    - _Requirements: R29.7, R16.4, R12.7_

  - [~] 11.3 Add the chat `nav.PageEntry` and generalise the badge map
    - `PageEntry("chat", "/admin/chat", "Chat", "viewer", "Growth", 30)`. The `order_hint` must be
      fresh and at the end of its group so no existing entry moves relative to another: `Growth`
      currently holds `dashboard` at 10 and `tasks` at 20
    - Replace the single `BADGE_KEY` with the `BADGES` map the design declares, keeping `build_nav`'s
      signature and its existing contract for `pending` unchanged, and add `chat_unread_total`
      returning `None` immediately when `auth.current_user()` is `None` — which is both correct for a
      per-user badge and what keeps the existing sidebar property tests running without a database
    - `tests/test_prop_nav_regression.py` asserts every legacy entry survives with its label and that
      the per-role count never falls below the legacy count. Adding entries satisfies both, so that
      file needs no edit — but re-run it, because an `order_hint` collision or a changed label is
      exactly what it catches
    - _Requirements: R11.4, R11.9, R30.6_

  - [~] 11.4 Add the chat configuration variables to `.env.example`
    - `CHAT_EDIT_WINDOW_SECONDS`, `CHAT_DELETE_WINDOW_SECONDS`, `CHAT_POLL_INTERVAL_MS`,
      `CHAT_IDLE_STOP_SECONDS` and the six rate-limit variables, each with its documented default
    - They must go **above** the generated marker
      `# ---- product connectors (generated from growth_api/app/registry.py) ----`.
      `scripts/sync_env_example.py` rewrites only the block below that marker and
      `scripts/sync_env_example.py --check` runs in the suite, so a variable added below it is deleted
      by the next regeneration and a variable added below it in a way the generator does not produce
      fails the check
    - Verify with `python scripts/sync_env_example.py --check` before moving on
    - _Requirements: R29.12, R6.8, R15.8, R10.2_

  - [ ]* 11.5 Write the session-organisation property test
    - **Property 27: A request's organisation comes from the session and nothing else**
    - `tests/test_prop_session_org.py`. For every chat route, generate a session organisation and an
      organisation identifier injected as a path, query or form parameter; assert the response is
      identical to the request without the injected value and that no row of another organisation is
      read or written; and assert PostgreSQL refuses a child row whose `org_id` disagrees with its
      parent's. Task 22.5 extends this file with the marketplace routes
    - **Validates: Requirements 14.1, 14.2, 14.4, 14.9, 24.6, 29.4**
    - _Requirements: R14.1, R14.2, R14.4, R14.9, R29.4_

  - [ ]* 11.6 Write the derived-count property test
    - **Property 30: Every rendered count is derived at request time**
    - `tests/test_prop_derived_counts.py`. Mutate the underlying rows directly in the database,
      re-request the page, and assert the rendered value changed accordingly with no process restart
      and no cache invalidation. Cover the group list counts and the chat badge here; task 20.5 extends
      this file with the resubmission count, the queue age and the pending count
    - **Validates: Requirements 30.8, 1.10, 11.4, 19.5, 23.2, 23.7**
    - _Requirements: R30.8, R1.10, R11.4_

  - [ ]* 11.7 Write the wiring guard tests
    - Extend `tests/test_chat.py`: after `jobs.register_handlers()`, assert `chat_retention_sweep` and
      `chat_activity_digest` are both in `jobs.HANDLERS`; assert `/admin/chat` is present in
      `nav.build_nav("viewer", ...)` and absent for an unauthenticated render; and assert every chat
      environment variable name appears in `.env.example` above the generated marker
    - _Requirements: R29.7, R29.12, R30.6, R11.4_

- [~] 12. Checkpoint — chat is complete
  - Start the database with `scripts/dev_test_db.sh`, hold the WSL VM open in a second terminal, and
    point `GROWTH_DB_URL` at the address the script printed rather than at 127.0.0.1
  - Run `pytest tests/test_chat.py tests/test_chat_poll.py` and the fourteen chat property files, then
    `pytest tests/test_prop_nav_regression.py tests/test_repo_state.py` to confirm the four wiring
    edits broke nothing
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 13. Add the marketplace schema as `017_marketplace.sql`

  Everything from here to task 22 rests on **A1 option (a)**, which the product owner has not
  confirmed. Under option (b) tasks 16 and 19 and part of 20 are rewritten and the rest survives;
  under option (c) tasks 13 to 22 are dropped whole. This is why chat came first.

  - [~] 13.1 Write `growth_api/app/sql/017_marketplace.sql`
    - Transcribe the DDL from the design's Data Models section without alteration: `strategy_listings`,
      `listing_documents`, `listing_figures`, `listing_decisions`, `listing_publications`. No column on
      `organisations` — A14 removes the only policy switch that would have existed
    - **Amendment 1 (task 1.1) lands here:** the `listing_decisions.kind` CHECK constraint carries
      twelve values, including `reopened`
    - Carry the asymmetric field bounds exactly: upper bounds unconditional, lower bounds only once the
      field is non-empty, so a draft is saveable before it is complete while 199 characters of
      methodology is still refused. Presence of each Required_Field is checked at submission by
      `check_action`, which is the moment the requirement attaches
    - Carry `listings_published_needs_external` one-directionally, not as a biconditional: a suspended
      listing keeps the identifier it was published under because the withdrawal job needs it to name
      the row it is withdrawing
    - Carry the three invariants on the history rows — a `published` decision has an external
      identifier, an `approved` decision has a fingerprint, a bulk parent row is the only row without a
      listing — plus the partial unique index that refuses a second confirmed publication for one
      external identifier
    - Same `test_repo_state.py` invariants as task 2.1: `017_` is the next number, `IF NOT EXISTS`
      throughout, `001`–`004` untouched, five Compose services
    - _Requirements: R29.1, R29.2, R29.4, R29.13, R17.4, R17.5, R17.8, R18.1, R18.3, R18.5, R18.7, R19.1, R20.11, R22.1, R22.2, R26.4, R26.5, R28.8_

  - [~] 13.2 Extend `scripts/check_migrations.py` and verify double application
    - Add the five marketplace table names to `INTERESTING`
    - Verify with `python scripts/check_migrations.py` rather than the suite, since the change is
      schema-only. The script's double application is the point: `migrate.run()` re-applies every file
      on every startup, inside one transaction, so a statement that is not a second-run no-op aborts
      the whole startup
    - Probe the refusals the design records as verified: an unknown listing status or billing period, a
      lower-case currency code, a 199-character methodology, a period ending before it starts, a
      `saas_reported` figure with no source timestamp, an `approved` decision with no fingerprint, a
      `published` decision with no external identifier, a `published` listing with no external
      identifier, a failed publication with no reason, an eleventh document, and a non-hex digest
    - _Requirements: R29.1, R29.2, R29.4_

  - [ ]* 13.3 Extend the migration idempotency property test
    - Extend `tests/test_prop_migrations_apply_twice.py` (created in task 2.3) to generate marketplace
      rows as well, so **Property 32** covers both new files
    - **Validates: Requirements 29.1, 29.2, 29.13**
    - _Requirements: R29.1, R29.2, R29.13_

- [ ] 14. Build the marketplace rule core as data

  - [~] 14.1 Create `growth_api/app/marketplace.py` with `STATUSES`, `DECISION_KINDS` and `ACTIONS`
    - `STATUSES`, `STATUS_LABEL`, `PUBLICLY_VISIBLE`, `TERMINAL`, `EDITABLE`, the five `ACTOR_*`
      constants, the frozen `Action` dataclass and the `ACTIONS` table exactly as the design declares
      it, keyed by **action** rather than by `(from, to)` — `archive` is reachable by the creator from
      three statuses and by a reviewer from two others under a different actor rule, and `publish` and
      `reassign_creator` change no status at all
    - **Amendment 1 (task 1.1) lands here too:** `DECISION_KINDS` holds twelve values including
      `reopened`, and `ACTIONS` carries the
      `"reopen": Action("reopen", "Reopen", frozenset({"rejected"}), "draft", ACTOR_CREATOR, "reopened")`
      row that implements R20.11
    - Add an empty `APIRouter`; do not wire it into `main.py` yet, that is task 22.1
    - _Requirements: R19.1, R19.2, R19.3, R19.4, R20.11, R20.13, R22.1, R27.7, A14_

  - [~] 14.2 Implement `check_action`, `available_actions` and `second_reviewer_available`
    - `check_action` refuses in the fixed order the design declares. Steps 3 and 4 are the ones that
      matter most: both R21.1 and R21.3 are true in a one-admin organisation, and R21.3's message — a
      second account with the `admin` role or above is required — is the one that tells the reader what
      to do about it, so it is chosen first
    - There is **no owner exemption**. `tasks.py` exempts the platform owner from its self-review
      refusal because a one-person organisation would otherwise never close a task; A14 removes that
      exemption here, because a listing that becomes publicly visible is exactly the case where a
      second pair of eyes is the point
    - `available_actions` derives the renderable controls from `check_action` with
      `note="x" * min_note_chars` substituted, so a note-bearing action is offered and its note
      collected by the form, exactly as `tasks.available_transitions` does
    - _Requirements: R20.13, R20.14, R21.1, R21.2, R21.3, R21.4, R21.5, R21.6, R20.5, R27.7, R27.8, R24.6_

  - [ ]* 14.3 Write the separation-of-duties property test
    - **Property 20: A listing is never reviewed by the person who wrote it**
    - `tests/test_prop_listing_self_review.py`. For every platform rank of at least 4 including `owner`,
      assert approve, reject and request-changes are refused when the acting user is the
      Listing_Creator; that the refusal is a 409 naming the second `admin` account when no other active
      account of rank 4 or above exists and a 403 naming the rule when one does; and that in both cases
      the status and the decision history are unchanged
    - **Validates: Requirements 21.1, 21.2, 21.3, 21.7, 21.8**
    - _Requirements: R21.1, R21.2, R21.3, R21.7, R21.8_

- [ ] 15. Implement the Content_Fingerprint

  - [~] 15.1 Implement `canonicalise`, `reviewable_content` and `fingerprint`
    - `REVIEWABLE_FIELDS` in the declared order, `REQUIRED_FIELDS`, `PUBLIC_TEXT_FIELDS`
    - `canonicalise` removes only formatting that carries no meaning: NFC normalise, CRLF to LF, strip
      trailing whitespace per line, strip leading and trailing blank lines, collapse three or more
      newlines to two. Paragraph breaks survive because a reviewer read paragraphs
    - `reviewable_content(listing, documents, figures)` is the **A1 hinge**: the fingerprint, the
      compliance gate, the review screen renderer and the publication payload all consume this mapping
      and none reads the table directly, so option (b) changes this adapter and the interface and
      nothing else. Render figures as the declared pipe-joined string sorted ascending and documents as
      `{sha256}|{filename}` sorted ascending, so re-ordering rows does not move the digest but changing
      one does
    - `fingerprint` is SHA-256 over the version tag and then each field **length-framed**, not
      separator-joined: a value containing the separator would otherwise let two different listings
      frame to the same bytes, which is the one way a content-addressed approval gate can be defeated
      without touching the database
    - Store nothing on the listing row. Deriving it at the four moments the design names means a
      forgotten writer cannot exist; a derived column would need a writer on every path that touches
      any of the ten fields including both child tables, and the first one anybody forgets is the one
      that leaves an approval looking valid against changed content
    - _Requirements: R22.1, R22.2, R22.8, R20.1, R20.2, R25.1_

  - [ ]* 15.2 Write the fingerprint property test
    - **Property 19: The fingerprint moves for every meaningful change and for no other**
    - `tests/test_prop_listing_fingerprint.py`, pure, no database, `max_examples=300`. Assert the digest
      is stable for the same input; that changing, adding or removing any field value, document digest,
      document name or figure changes it; that re-ordering documents or figures does not; that two
      mappings differing only in trailing whitespace, line endings or blank-line runs agree; and that
      no pair of distinct mappings collides through separator ambiguity
    - **Validates: Requirements 22.2, 22.8**
    - _Requirements: R22.2, R22.8_

- [ ] 16. Implement listing content

  This task and task 19 are the two that A1 option (b) would rewrite, because they own the content of
  record. Everything else in the module survives that answer.

  - [~] 16.1 Implement `create_listing`, `validate_fields` and `set_reviewable_fields`
    - `create_listing` persists the Session_Org, the creating user as the single Listing_Creator, the
      creation timestamp and status `draft`, prefilling creator information from the user record
    - `validate_fields` enforces `FIELD_BOUNDS`, the four billing periods and the ISO-4217-shaped
      currency, refusing with 400 naming the field, the bound and the submitted length or value. It
      must agree exactly with the column CHECKs, including the asymmetry: an empty value is acceptable
      in a draft for a field whose lower bound is non-zero
    - `set_reviewable_fields` accepts edits only from the Listing_Creator and only while the status is
      `draft` or `changes_requested`; a non-creator is 403 naming the creator **including at ranks
      `admin` and `owner`**; any other status is 409 naming that status
    - An edit to an `approved` listing sets the status to `draft` and appends an `approval_revoked`
      decision while retaining the earlier `approved` row — the approval was of particular words, and
      keeping it after they changed would make the record false
    - _Requirements: R17.1, R17.2, R17.3, R17.4, R17.5, R17.6, R17.9, R20.3, R20.4, R20.5, R22.7, R27.8, R29.14_

  - [~] 16.2 Implement the supporting document surface
    - `add_document`, `remove_document` and the `documents` read, each stored through
      `storage.save_stream` under the existing extension allow-list, signature check and streaming size
      cap, with the key derived by the Attachment_Store and never supplied by the requester
    - Cap at 10 per listing, refusing with 409 naming the cap; the `seq BETWEEN 1 AND 10` CHECK plus
      the unique `(listing_id, seq)` index means an eleventh document has no legal `seq` to take
    - _Requirements: R17.7, R17.8, R17.10, R14.10, R29.9_

  - [~] 16.3 Implement the performance and backtesting figure surface
    - `add_figure`, `remove_figure` and the `figures` read. Every figure carries a Performance_Source of
      exactly `creator_submitted` or `saas_reported`, a complete measurement period and a scope of 1 to
      200 characters, refusing with 400 naming each absent element and naming both dates when the end
      precedes the start
    - `value_text` is stored as submitted text, never as a numeric: R18.2 requires it stored exactly as
      submitted and R18.4 forbids any arithmetic over it. A numeric column invites exactly the
      aggregation the requirement prohibits
    - `saas_reported` has **no writer on day one**, and that is deliberate rather than an omission: R18.3
      restricts the value to data from `POST /events` or `SAAS_READONLY_DSN`, and no SaaS strategy feed
      exists. The value is in the CHECK and in `PERFORMANCE_SOURCES`, the column and the required
      `source_at` are in the schema, and nothing writes it
    - Render a listing holding no figure as `No performance data supplied`, never as a computed or
      placeholder figure
    - _Requirements: R18.1, R18.2, R18.3, R18.4, R18.5, R18.6, R18.7, R18.8, R18.9, R18.10_

  - [~] 16.4 Create `tests/test_marketplace.py` and `tests/marketplace_strategies.py`
    - Same fixture shape as task 4.3, modelled on `tests/test_publishing.py`: session-scoped autouse
      `migrated` calling `migrate.run()`; autouse `clean` truncating the five marketplace tables plus
      `notifications`, `notification_preferences`, `jobs`, `audit_log`, `users` with
      `RESTART IDENTITY CASCADE`, then `DELETE FROM organisations WHERE id > 1`, and clearing
      `PUBLICATION_INTERFACE` both before and after; the `user(email, role, org_id, name)` helper; and
      `acting(u)` setting `auth.CURRENT_USER` so `audit()` records a real actor
    - Carry `test_publishing.py`'s second idiom: a recording stub inserted into the empty registry for
      the duration of a test and removed afterwards, so the registry is empty again for the test that
      asserts it is. This is how "nothing was transmitted" becomes observable at all
    - `tests/marketplace_strategies.py` in the shape of `tests/saas_strategies.py`: `listing_content()`,
      `action_sequences()`, `figure_sets()`
    - Add the content example tests: the field bounds, the pricing triple, the figure validation, the
      document cap, and the creator-only edit rule at ranks `admin` and `owner`
    - Verify with `pytest tests/test_marketplace.py`
    - _Requirements: R17.4, R17.6, R17.7, R17.8, R18.5, R18.6, R18.7, R20.5, R26.1_

  - [ ]* 16.5 Write the creator-edit property test
    - **Property 25: Only the creator edits, and only while the listing is editable**
    - `tests/test_prop_listing_edit_window.py`. Generate a status and an acting user; assert an edit is
      accepted exactly when the actor is the Listing_Creator and the status is `draft` or
      `changes_requested`, that a non-creator is 403 naming the creator including at `admin` and
      `owner`, and that any other status is 409 naming that status
    - **Validates: Requirements 17.9, 20.3, 20.4, 20.5, 27.8**
    - _Requirements: R17.9, R20.3, R20.4, R20.5, R27.8_

  - [ ]* 16.6 Write the field bound agreement property test
    - **Property 26: A field bound is the same bound in Python and in PostgreSQL**
    - `tests/test_prop_listing_field_bounds.py`. For any field value, pricing triple, measurement period
      and scope, assert the Python validator and the column CHECK agree on acceptability; that a
      refusal is a 400 naming the field, the bound and the submitted length or value; that a draft may
      hold an empty value for a field whose lower bound is non-zero while a submission is refused with
      400 naming every absent Required_Field; and that no accepted value is stored truncated or coerced
    - **Validates: Requirements 17.4, 17.6, 18.5, 18.6, 18.7, 20.1, 20.2**
    - _Requirements: R17.4, R17.6, R18.5, R18.6, R18.7, R20.1, R20.2_

  - [ ]* 16.7 Extend the count cap property test with the document cap
    - Extend `tests/test_prop_count_caps.py` (created in task 6.8) with the 10-document listing cap, so
      **Property 12** covers all four caps including two concurrent additions at the cap
    - **Validates: Requirements 2.7, 8.5, 9.12, 17.7, 17.8**
    - _Requirements: R17.7, R17.8_

- [ ] 17. Implement the compliance gate over publicly visible listing text

  - [~] 17.1 Implement `run_compliance` and `compliance_is_current`
    - Run the blocking and warning rules over every field in `PUBLIC_TEXT_FIELDS` with
      `kind="listing_field"` so no disclaimer is appended, plus **one** additional run over the
      `disclaimer` field with `kind="content"`, which carries the ASCI obligation and whose `fixed_text`
      is persisted there. Running the public-channel kind over all seven fields would append seven
      copies of the disclaimer; concatenating the seven and checking once would produce a corrected
      blob with nowhere to store it. Nothing is weakened — every blocking pattern runs over every public
      field
    - Store the full result in `strategy_listings.compliance` **together with the fingerprint it ran
      against**. That is what turns R25.8 from a promise into a comparison: `compliance_is_current`
      compares the stored fingerprint with the fingerprint of the content now, so an edit after a gate
      run makes the stored result stale by arithmetic and `check_action` refuses the approval until the
      gate has run again
    - Restrict every statement about VyomQuant that Growth OS itself generates to `product_facts.json`,
      and exclude profit, return and win-rate claims from every generated text
    - _Requirements: R25.1, R25.2, R25.3, R25.4, R25.5, R25.6, R25.7, R25.8_

  - [ ]* 17.2 Write the compliance currency property test
    - **Property 21: No approval is recorded against text the compliance gate has not seen**
    - `tests/test_prop_listing_compliance.py`. Generate a sequence of field edits and gate runs; assert
      an `approved` decision is recorded only when the stored result's fingerprint equals the current
      content's and carries no blocking finding; that a blocking finding refuses with 400 naming every
      rule key and leaves the status unchanged; and that the persisted disclaimer of an approved listing
      carries the ASCI text from `compliance.py` exactly once
    - **Validates: Requirements 25.1, 25.2, 25.3, 25.4, 25.8**
    - _Requirements: R25.1, R25.2, R25.3, R25.4, R25.8_

- [ ] 18. Implement the decision engine and the append-only history

  - [~] 18.1 Implement `perform`
    - One `db.tx()` carrying the status change, the Review_Decision row, the notification enqueue and
      the audit row, so a failure part way through leaves no partially applied change
    - The concurrency gate is the claiming
      `UPDATE strategy_listings SET status = %s, updated_at = now() WHERE id = %s AND org_id = %s AND status = %s RETURNING *`
      against the status read a moment ago. A second concurrent decision changes no row; `perform` then
      re-reads the status inside the same transaction and raises 409 naming what it found at write time
    - For an action whose `to_status` is `None` the UPDATE is omitted and the guard becomes a
      `SELECT ... FOR UPDATE` over the same predicate, so a publish enqueue cannot race an approval
      revocation
    - Append exactly one decision row per status change with the acting user, the previous status, the
      new status, the Decision_Kind, the note, the fingerprint at that moment and the timestamp. Write
      no `UPDATE` and no `DELETE` statement against `listing_decisions` anywhere in the module — that
      absence is the enforcement of R22.3, because `growth-api` connects as the cluster superuser and a
      `REVOKE` would have no effect while making a reader believe otherwise
    - _Requirements: R20.1, R20.6, R20.7, R20.8, R20.9, R20.10, R20.11, R20.12, R20.13, R20.14, R20.15, R22.1, R22.3, R22.4, R27.1, R27.4, R27.5, R27.6, R27.7, R27.8, R28.7, R29.14_

  - [~] 18.2 Implement bulk decisions and the history reads
    - Bulk mode reuses `publishing.approve`'s shape exactly: one parent `listing_decisions` row with a
      null `listing_id` carrying the count, then one child row per listing carrying
      `bulk_of = parent.id`, so "one person approved nine listings after reading them once" stays
      distinguishable from nine individual reviews. A listing the bulk cannot act on is reported and
      skipped rather than failing the batch
    - `decisions`, `approved_decision`, `resubmission_count`, `reassign_creator`. The resubmission count
      is derived from the decision rows, never stored, and `reassign_creator` appends a
      `creator_reassigned` decision, audits both user identifiers, and applies the self-review refusal
      to the **new** creator
    - _Requirements: R19.5, R19.6, R22.5, R22.6, R21.7, R28.8, R24.1_

  - [ ]* 18.3 Write the status reachability property test
    - **Property 17: Every status a listing holds was reached through the declared table**
    - `tests/test_prop_listing_status_chain.py`, stateful over `action_sequences()`, asserting after
      every step. Assert the stored status is always one of the eight; that each accepted action set the
      status its `ACTIONS` row declares and appended exactly one decision row whose `from_status` and
      `to_status` match; that replaying the decision chain reconstructs the status history exactly; that
      no action leaves `archived`; and that the derived resubmission count equals the number of accepted
      `resubmit` actions
    - **Validates: Requirements 19.1, 19.4, 19.5, 20.6, 20.7, 20.8, 20.10, 20.11, 20.12, 22.1, 27.1, 27.4, 27.5, 27.6, 27.8**
    - _Requirements: R19.1, R19.4, R19.5, R20.6, R20.7, R20.8, R20.10, R20.11, R20.12, R22.1, R27.1, R27.4, R27.5, R27.6, R27.8_

  - [ ]* 18.4 Write the concurrent decision property test
    - **Property 22: Concurrent decisions resolve to exactly one**
    - `tests/test_prop_listing_concurrency.py`, `max_examples=30` with the reason in the docstring: each
      example opens two real connections. Assert exactly one of a concurrent pair is applied, the other
      is refused with 409 naming the status found at write time, exactly one decision row is appended,
      and the resulting status is the one the winning action declares
    - **Validates: Requirements 20.15, 20.13, 20.14**
    - _Requirements: R20.15, R20.13, R20.14_

  - [ ]* 18.5 Write the public visibility gate property test
    - **Property 18: Nothing becomes publicly visible without a matching approval**
    - `tests/test_prop_listing_visibility_gate.py`, with a recording stub in `PUBLICATION_INTERFACE` so
      "nothing was transmitted" is observable. Assert content is transmitted only when the status is
      `approved` **and** the current fingerprint equals the one on the most recent `approved` decision;
      that `published` is held only when a confirmation naming an external identifier was recorded; that
      any edit to any reviewable field, document or figure of an approved listing moves it to `draft`
      with an `approval_revoked` decision while retaining the earlier `approved` row; and that no
      `UPDATE` or `DELETE` against `listing_decisions` exists in the module source
    - **Validates: Requirements 22.3, 22.4, 22.6, 22.7, 24.1, 24.2, 26.5, 19.3**
    - _Requirements: R22.3, R22.4, R22.6, R22.7, R24.1, R24.2, R26.5, R19.3_

  - [ ]* 18.6 Extend the atomic write property test with the marketplace writes
    - Extend `tests/test_prop_atomic_writes.py` (created in task 6.9) with a status change carrying its
      decision row and notification, and with a bulk decision, so **Property 31** covers both modules
    - **Validates: Requirements 29.14**
    - _Requirements: R29.14_

  - [ ]* 18.7 Write the review flow example tests
    - Extend `tests/test_marketplace.py`: the full submit, request-changes, resubmit, approve path; the
      20-character note refusal with R20.9's exact sentence; the reopen path proving **amendment 1**
      writes a `reopened` decision and retains every earlier decision; the archival of a `published`
      listing refused with 409 requiring suspension first; and the complete decision history rendering
      oldest first with the abbreviated fingerprint
    - Snapshot the row sets before each refused request and compare afterwards, for the same reason as
      task 5.4
    - _Requirements: R20.7, R20.9, R20.10, R20.11, R22.5, R22.8, R27.7_

- [ ] 19. Implement the publication seam

  No connector is added here and none is added anywhere in this plan. NG1 holds: the five social
  platforms need developer applications created and reviewed under VyomQuant's own accounts, and none
  of those credentials exists or can be created from this repository.

  - [~] 19.1 Implement the registry, the payload and the dispatcher
    - `MARKETPLACE_TARGET`, `PUBLICATION_ENV = ("MARKETPLACE_API_BASE_URL", "MARKETPLACE_API_TOKEN")`
      and `PUBLICATION_INTERFACE = {}` — **empty**, with a test asserting it stays empty, exactly as
      `publishing.CONNECTORS` is
    - `publication_payload` carries the approving decision identifier, the approved fingerprint, and
      every figure's Performance_Source and measurement period
    - `_dispatch_publication` is `publishing._dispatch_publish`'s twin: look the target up, and when
      the key is absent raise a message naming what a person has to do. Use `urllib.request` with an
      explicit `https://` scheme assertion, as `integrations.py` already establishes, so no package is
      added. Read credentials from the environment at call time, never from a row, never logged, never
      rendered
    - _Requirements: R26.1, R26.2, R26.6, R26.7, R26.11, R26.12, R18.8, R29.6_

  - [~] 19.2 Implement `publish_job` and `withdraw_job` on the retry-versus-refusal line
    - Re-check both preconditions inside the handler rather than trusting the enqueue, which was minutes
      or hours ago. The two fall on opposite sides of the retry line, and the requirements put them
      there rather than taste:
    - **Refusal** — the fingerprint moved since approval (R22.6, R24.1). No retry can make it true: a
      fresh review records a new approval with a new fingerprint, which produces a new idempotency key
      and therefore a new job. Write a `listing_publications` row with outcome `refused`, notify the
      reviewer, and **return normally** so the job is `done`. Burning five attempts would bury the
      reason under a backoff
    - **Failure** — the status is no longer `approved` (R24.2 says fail, and unlike the fingerprint case
      the condition can become true again inside the backoff window because a reviewer can restore a
      suspended listing or re-approve a withdrawn one); or no implementation is registered; or a
      configuration variable is absent; or the transport failed. **Raise**, with a message naming the
      Marketplace_Target write API, every name in `PUBLICATION_ENV` and the listing identifier, so
      `jobs.fail` retries with the existing backoff up to `max_attempts`
    - Append one `listing_publications` row per attempt, holding the attempt timestamp, the outcome, the
      external identifier on success and the failure reason on failure, and never formatting a
      credential value into that reason
    - Send R26.9's exhaustion notification from inside the handler on its final attempt, identified by
      `job["attempts"] >= job["max_attempts"]` because `jobs.claim` increments before the handler runs.
      Record the hole in the docstring rather than implying it is closed: if the worker process dies,
      `jobs.reap` marks the row failed without the handler running and the notification is missed. The
      derived state reads the jobs row, not the notification, so the screens stay truthful and the
      nudge is best-effort
    - _Requirements: R26.2, R26.4, R26.5, R26.8, R26.9, R26.10, R26.13, R24.1, R24.2, R22.6, R27.1, R27.3, R29.7_

  - [~] 19.3 Implement `publication_state` — **amendment 3 (task 1.3) is applied here**
    - Derive one of `not_attempted`, `in_flight`, `confirmed`, `withdrawal_unconfirmed`,
      `attempts_exhausted` from `listing_publications` plus the jobs row that owns the current attempt
      chain, in the shape of `publishing.rollup`. Hold the value on no column anywhere
    - Per amendment 3, `attempts_exhausted` is derived from the **jobs row being `failed`**, which is
      what makes the `/admin/jobs` retry link in task 20.3 the honest operator path once R26.4's fixed
      idempotency key has been consumed
    - A suspended listing whose newest withdrawal is unconfirmed derives `withdrawal_unconfirmed` and
      renders as `Suspended, withdrawal unconfirmed` rather than as withdrawn
    - _Requirements: R19.7, R19.8, R26.9, R26.10, R27.2, R27.3_

  - [ ]* 19.4 Write the publication state property test
    - **Property 23: Publication state is a function of the attempt rows**
    - `tests/test_prop_publication_state.py`, pure where it can be, `max_examples=300`. Generate attempt
      rows and a listing status; assert the derived state is one of the five and is determined entirely
      by those rows, the status and the owning job row; that no column holds it; that an unconfirmed
      withdrawal on a suspended listing derives `withdrawal_unconfirmed`; and that an exhausted job
      derives `attempts_exhausted` while the status stays `approved`
    - **Validates: Requirements 19.7, 19.8, 26.9, 26.10, 27.2, 27.3**
    - _Requirements: R19.7, R19.8, R26.9, R26.10, R27.2, R27.3_

  - [ ]* 19.5 Write the absent-interface property test
    - **Property 24: An absent publication interface refuses and explains, never simulates**
    - `tests/test_prop_publication_absent.py`. With `PUBLICATION_INTERFACE` empty, assert the job
      transmits nothing, fails with a message naming the write API, every name in `PUBLICATION_ENV` and
      the listing identifier; that the status stays `approved`; that one publication row is appended per
      attempt; that no `Published` state is rendered for anything; and that repeated publish actions for
      one listing and one approved fingerprint produce exactly **one** job row — which is R26.4's fixed
      idempotency key observed, and the reason amendment 3 exists
    - **Validates: Requirements 26.1, 26.2, 26.3, 26.4, 26.6, 26.13**
    - _Requirements: R26.1, R26.2, R26.3, R26.4, R26.6, R26.13_

  - [ ]* 19.6 Extend the leakage property test with the publication credentials
    - Extend `tests/test_prop_no_leakage.py` (created in task 10.5) with generated credential values
      bound to `MARKETPLACE_API_BASE_URL`, `MARKETPLACE_API_TOKEN` and `SAAS_READONLY_DSN`, so
      **Property 29** covers R26.12 and R28.10: no rendered page, error response, audit row, job error
      or log record contains any of them, and a credential absence is reported by naming the variable
      only
    - **Validates: Requirements 12.8, 16.11, 26.12, 28.10**
    - _Requirements: R26.12, R28.10_

- [ ] 20. Add the marketplace routes and renderers

  - [~] 20.1 Add the creator routes and the single action route
    - `GET /admin/marketplace`, `GET /admin/marketplace/new`, `POST /admin/marketplace`,
      `GET /admin/marketplace/{id}`, `POST .../fields`, `POST .../documents`, `POST .../figures`,
      `GET /admin/marketplace/{id}/document/{did}`
    - `POST /admin/marketplace/{id}/action` is the **single** action handler for every status change: it
      calls `perform` and lets `check_action` decide. One route per verb would be a second place for the
      answer to live, and the first time the two disagree the button is the one that wins
    - Every handler a plain `def`; every route guarded by `auth.require_role`, with the floors the design
      tabulates; the document route re-checks at request time that the requester's organisation equals
      the listing's and that the requester is either the Listing_Creator or of rank at least 4
    - _Requirements: R17.1, R17.10, R17.11, R19.8, R20.3, R20.13, R21.6, R22.5, R23.8, R24.3, R24.4, R24.5, R24.6, R24.8, R30.3, R30.4_

  - [~] 20.2 Add the review queue, the review screen and the bulk route
    - `GET /admin/marketplace/review` guarded at `admin`, ordered by the timestamp of the most recent
      `submitted` or `resubmitted` decision ascending, rendering the strategy name, the creator display
      name, the submission timestamp, the age in whole hours and the resubmission count per entry.
      Hold it to the design's three-statement budget
    - `GET /admin/marketplace/review/{id}` renders the complete Reviewable_Field_Set, every
      Performance_Source and measurement period, the document list, the most recent compliance result,
      the complete decision history with abbreviated fingerprints, and exactly the decision controls
      `available_actions` returns — including the statement that the controls are withheld when the
      acting user is the creator
    - `POST /admin/marketplace/review/bulk` for the bulk decision
    - _Requirements: R23.1, R23.2, R23.3, R23.4, R23.5, R23.7, R22.5, R22.8, R21.8, R28.8_

  - [~] 20.3 Add the marketplace renderers — **amendment 3 (task 1.3) is rendered here**
    - Render through `ui.admin_page` inside the existing admin layout, every timestamp in `DISPLAY_TZ`,
      every person-supplied value escaped, and the Listing_Status label and the derived
      Publication_State as **two separate values** on every screen showing a listing
    - While `PUBLICATION_INTERFACE` holds no implementation, render the publication control together
      with the text naming the missing write API, and render no `Published` state for any listing
    - Per amendment 3, when the derived state is `attempts_exhausted` render the publication control as
      a link to that job at `/admin/jobs` with the sentence explaining that the idempotency key is fixed
      at the listing and its approved fingerprint, so a retry belongs on the jobs page and a new job
      comes only from a fresh approval
    - Render the resubmission count beside the status label when it is at least 1 and the status is
      `pending_review`
    - _Requirements: R19.2, R19.6, R19.8, R26.3, R26.4, R26.9, R27.2, R30.1, R30.5, R30.6, R30.7, R30.8, R25.6, R25.7_

  - [ ]* 20.4 Extend the escaping property test with the listing surfaces
    - Extend `tests/test_prop_output_escaping.py` (created in task 8.9) with listing field values and
      decision notes, so **Property 28** covers every page this feature serves
    - **Validates: Requirements 30.5, 8.9, 17.10, 22.5**
    - _Requirements: R30.5, R17.10, R22.5_

  - [ ]* 20.5 Extend the derived-count property test with the marketplace counts
    - Extend `tests/test_prop_derived_counts.py` (created in task 11.6) with the resubmission count, the
      queue age in hours and the pending count, so **Property 30** covers both modules
    - **Validates: Requirements 30.8, 1.10, 11.4, 19.5, 23.2, 23.7**
    - _Requirements: R30.8, R19.5, R23.2, R23.7_

  - [ ]* 20.6 Write the marketplace route guard enumeration test
    - Extend `tests/test_marketplace.py`: walk `marketplace.router` and assert every route carries
      `require_role` at the expected floor, with the review queue and review screen at `admin` and the
      creation and editing routes at `editor`. A new route added without a guard fails this
    - Assert the status label map is total over the eight statuses and injective
    - _Requirements: R19.2, R21.5, R21.6, R23.5, R24.3_

- [ ] 21. Implement marketplace notifications and the audit trail

  - [~] 21.1 Implement the marketplace notifications and audit rows
    - `listing_submitted` to every active user of rank at least 4 excluding the acting user, within the
      submitting request, with a `dedupe_key` naming the listing and the submission ordinal; a decision
      notification to the creator for `approved`, `rejected`, `changes_requested` and `approval_revoked`
      carrying the note; `published` to both the creator and the approving reviewer; `suspended` to the
      creator with the note
    - Use the existing `marketplace` category with in-app on and email off by default, resolving every
      email recipient from `users.id`; add no category
    - Write an audit row through `auth.audit` for listing creation, submission, each decision, each
      publication and withdrawal attempt outcome, suspension, restoration, archival and creator
      reassignment, each recording the acting user, the listing and the resulting status, and
      distinguishing a bulk decision by the action name and the count. Exclude every credential value
      and `SAAS_READONLY_DSN` from every row
    - _Requirements: R28.1, R28.2, R28.3, R28.4, R28.5, R28.6, R28.7, R28.8, R28.9, R28.10, R29.8, R29.10_

  - [ ]* 21.2 Extend the notification audience property test with the submission audience
    - Extend `tests/test_prop_notification_audience.py` (created in task 10.3) with R28.1's audience and
      R28.2's dedupe key, so **Property 16** covers both modules
    - **Validates: Requirements 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.11, 28.1, 28.2**
    - _Requirements: R28.1, R28.2_

  - [ ]* 21.3 Write the notification and audit example tests
    - Extend `tests/test_marketplace.py`: the submission notification reaching every admin but not the
      submitter, the decision notification carrying the note, an audit row per decision recording the
      resulting status, and a bulk decision recorded with its count. Assert each against a real acting
      user set through `acting`, since an audit assertion against a NULL actor passes vacuously
    - _Requirements: R28.1, R28.3, R28.7, R28.8, R28.9_

- [ ] 22. Wire the marketplace into the application

  The same four edits as task 11, plus `safe.py`. Each is its own sub-task for the same reason.

  - [~] 22.1 Include `marketplace.router` in `growth_api/app/main.py`
    - _Requirements: R24.3, R30.1, R30.6_

  - [~] 22.2 Add `"marketplace"` to `jobs._HANDLER_MODULES`
    - Without it `listing_publish` and `listing_withdraw` are unregistered kinds, so every publish
      enqueue fails at `/admin/jobs` with "no handler" — which is the detection mechanism, not the
      intended behaviour
    - _Requirements: R29.7, R26.4, R27.1_

  - [~] 22.3 Add the two marketplace `nav.PageEntry` records and the review badge
    - `PageEntry("marketplace", "/admin/marketplace", "Strategy marketplace", "viewer", "Revenue", 40)`
      and
      `PageEntry("marketplace_review", "/admin/marketplace/review", "Marketplace review", "admin", "Revenue", 50)`.
      Both `order_hint` values must be fresh and at the end of the `Revenue` group, which currently
      holds `creators` at 10, `payouts` at 20 and `launch` at 30
    - Add `pending_listings` to the `BADGES` map from task 11.3, returning `None` immediately when
      `auth.current_user()` is `None`
    - Re-run `tests/test_prop_nav_regression.py`: adding entries satisfies both of its assertions, but
      an `order_hint` collision or a changed legacy label is exactly what it catches
    - _Requirements: R23.7, R30.6_

  - [~] 22.4 Add the credential names to `safe.py` and the variables to `.env.example`
    - Add `MARKETPLACE_API_TOKEN` to `safe.FIRST_PARTY_SECRET_ENVS`, which is what the redacting log
      filter reads through `_secret_values()`
    - Add **both** `MARKETPLACE_API_BASE_URL` and `MARKETPLACE_API_TOKEN` to
      `safe.DECLARED_FIRST_PARTY_ENVS`. This is load-bearing and easy to miss: `_check_var` enforces
      membership in `_permitted_names()`, so `safe_detail(check_vars=[...])` **raises
      `UnsafeDetail`** for a name in neither the registry nor that tuple — on the unhappy path, which
      is the only path that renders the message. R26.2 and R26.13 require the refusal to name those
      two variables, so without this edit the refusal that was supposed to explain itself raises
      instead
    - Add both variables plus `MARKETPLACE_TARGET` to `.env.example` **above** the generated connector
      marker, with empty values for the credential, and verify with
      `python scripts/sync_env_example.py --check`
    - _Requirements: R26.12, R28.10, R29.12, R26.2, R26.13_

  - [ ]* 22.5 Extend the session-organisation property test with the marketplace routes
    - Extend `tests/test_prop_session_org.py` (created in task 11.5) with every marketplace route, so
      **Property 27** covers both modules including R24.6
    - **Validates: Requirements 14.1, 14.2, 14.4, 14.9, 24.6, 29.4**
    - _Requirements: R24.6, R29.4_

  - [ ]* 22.6 Write the marketplace wiring guard tests
    - Extend `tests/test_marketplace.py`: after `jobs.register_handlers()`, assert `listing_publish` and
      `listing_withdraw` are both in `jobs.HANDLERS`; assert both nav entries appear for the roles that
      may reach them and neither for a lower rank; assert `PUBLICATION_INTERFACE` is empty; and assert
      `safe.safe_detail` renders both publication variable names without raising
    - _Requirements: R29.7, R29.12, R26.1, R26.2, R23.7_

- [~] 23. Checkpoint — the marketplace is complete
  - Run `pytest tests/test_marketplace.py` and the ten marketplace property files, then
    `pytest tests/test_prop_nav_regression.py tests/test_repo_state.py` to confirm the five wiring
    edits broke nothing
  - Remember the environment: the DSN the script printed, the WSL VM held open, and module-scoped runs
    rather than the full suite
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 24. Add the measurement and plan tests

  Every latency and throughput figure in R10.1 to R10.4, R13.4 and R23.6 is a measurement, not a
  property: running it 100 times tests the host, not the code. All three sub-tasks are therefore
  marked `slow` and excluded from the default run.

  - [ ]* 24.1 Write the chat latency and capacity benchmark
    - `tests/test_chat_latency.py`, marked `slow`. 25 polling clients against one process, 100 posted
      messages, p95 and max asserted for visibility latency (R10.1) and for the incremental request
      itself against a 10,000-message group (R10.3); the other admin pages sampled under the same load
      (R10.4)
    - Record in the docstring that these numbers are a property of this host, and that the design's
      contribution is headroom rather than a tight fit: 2.0 s worst-case poll wait plus 0.3 s p95 answer
      is 2.3 s against R10.1's 3 s
    - _Requirements: R10.1, R10.2, R10.3, R10.4_

  - [ ]* 24.2 Write the query plan assertions
    - Extend `tests/test_chat_latency.py`: `EXPLAIN (FORMAT JSON)` over the poll query against a
      10,000-message group, asserting an index scan on `uq_chat_messages_group_id` and no sequential
      scan; and over the review queue, asserting the partial `idx_listings_queue` is used
    - A plan assertion is not a measurement, but it settles that the access path the figures depend on
      is the one PostgreSQL chooses
    - _Requirements: R10.3, R23.6_

  - [ ]* 24.3 Write the search and queue benchmarks
    - Extend `tests/test_chat_latency.py`, marked `slow`: a seeded corpus for R13.4 at a million
      messages, and 10,000 listings for R23.6
    - Record the two-character limitation in the docstring: a trigram index needs three characters and
      R13.9 permits two, so R13.4's p95 is not reachable for a two-character query and the benchmark
      states that rather than hiding it behind a passing assertion
    - _Requirements: R13.4, R23.6_

- [ ] 25. Update `docs/growth-os-expansion.md`

  That document is the project's status source of truth and is currently accurate up to the publishing
  module only. Phase 3 reads "Everything — Not started" and Phase 6 reads "Blocked on B2".

  - [~] 25.1 Update the implementation status matrix
    - Replace Phase 3's single "Not started" row with the chat items and their honest statuses, in the
      document's own vocabulary (**Done** only where a test that runs asserts the behaviour), and
      replace Phase 6's "Blocked on B2" row with the marketplace items
    - Record the test counts and file names for `tests/test_chat.py` and `tests/test_marketplace.py` the
      way the Phase 2 and Phase 5 sections do, and list the 32 property files
    - Record the three amendments of task 1 with a pointer to
      `.kiro/specs/growth-os-chat-and-marketplace/amendments.md`, so a reader who finds the code
      disagreeing with `requirements.md` finds the reason
    - Mark the publication interface as **Not implemented** in the same words the YouTube/Instagram/X
      row uses, and state that `PUBLICATION_INTERFACE` is empty with a test asserting it stays empty
    - Supersede blocker **B6** on its specific point: B6 supposed Server-Sent Events fed by
      `LISTEN`/`NOTIFY` was the viable route on this stack, and A2 plus R10.9 rule out every held-open
      per-viewer transport. B6's wider observation — this repository holds no real-time transport of any
      kind — still stands, and the entry should say both
    - _Requirements: R29.1, R29.7, R26.1, R26.3, R10.9, R20.11, R8.12, R26.4_

  - [~] 25.2 Update the "Next increment, in order" section
    - Item 4 currently reads "Group chat, then the marketplace approval layer once decision 2 in §4 is
      answered". Replace it with what is actually left after this feature: activating workflow 16 so the
      retention sweep and the activity digest tick at all; the Marketplace_Target write API plus
      `MARKETPLACE_API_BASE_URL` and `MARKETPLACE_API_TOKEN` before any listing can be published; and
      the `saas_reported` figure writer, which needs a SaaS strategy feed that does not exist
    - Keep decision 2 in §4 open and say so plainly: the marketplace shipped on A1 option (a) as an
      assumption, and option (b) would rewrite the publication seam and the content-of-record adapter
      while the approval core survives
    - _Requirements: R26.1, R26.2, R18.3, R29.7_

  - [~] 25.3 Update the known-limitations list
    - Add, each in one sentence with its consequence: chat visibility latency is a measured target
      rather than a transport guarantee, and the measurement lives in a `slow`-marked test excluded from
      the default run; a two-character search query runs without trigram index support so R13.4's p95 is
      unreachable for it; the R26.9 exhaustion notification is best-effort because `jobs.reap` can mark
      a job failed without the handler running; an attachment object can be orphaned if the process dies
      between `storage.save_stream` and the commit, and no storage-side reconciliation exists; chat
      retention purges content but keeps the message row, so the fact that content existed outlives the
      content; and nothing unapproved is ever *transmitted*, but what the SaaS renders after accepting a
      listing is outside this repository
    - Leave the existing entries alone, including the suite-is-slow-on-WSL entry, which this feature
      makes more true rather than less
    - _Requirements: R10.1, R13.4, R26.9, R16.7, R24.1, R29.14_

- [~] 26. Final checkpoint
  - Start the database: `wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/<repo>/scripts/dev_test_db.sh`,
    hold the VM open in a second terminal, and set `GROWTH_DB_URL` to the DSN the script printed
  - `python scripts/check_migrations.py` first: it is the fastest check that both new migrations apply
    and re-apply
  - Then the full run, which takes hours on this host and is the only point at which it is worth it:
    `.\.venv\Scripts\python.exe -m pytest -q --deselect-slow` for the default suite, and the
    `slow`-marked measurement tests separately
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Sub-tasks marked `*` are test tasks and may be skipped for a faster MVP; every other sub-task is core
  implementation. Top-level tasks carry no `*`.
- **Tasks 1.1, 1.2 and 1.3 are the authoritative record of the three requirement amendments.**
  `requirements.md` is deliberately left unchanged. Amendment 1 is applied in tasks 13.1 and 14.1,
  amendment 2 in task 8.3, amendment 3 in tasks 19.3 and 20.3. Each of those tasks names the amendment
  it carries, so none can be implemented without encountering the reason.
- **Chat precedes the marketplace because chat has no unresolved product input.** The marketplace rests
  on A1 option (a), which the product owner has not confirmed. Under option (b), tasks 16 and 19 and
  part of 20 are rewritten and tasks 13, 14, 15, 17, 18, 20.2, 21 and 22 survive; under option (c),
  tasks 13 to 22 are dropped whole. Nothing before task 13 depends on the answer.
- **Non-Goal NG1 is absolute.** No task adds a YouTube, Instagram, X, Reddit or Telegram connector.
  `publishing.CONNECTORS` stays empty and `marketplace.PUBLICATION_INTERFACE` is created empty, each
  with a test asserting it stays that way. Both registries refuse with an explanatory message rather
  than simulating a success.
- Each of the 32 properties is one `hypothesis`-driven test file under `tests/test_prop_*.py`, matching
  the 21 property files this repository already has, and carries the header the design declares so a
  reader gets from a failure to the requirement without opening the design. Eight properties are
  created in the chat half and extended in the marketplace half, because they are one property spanning
  both modules: 12 (6.8 → 16.7), 16 (10.3 → 21.2), 27 (11.5 → 22.5), 28 (8.9 → 20.4), 29 (10.5 → 19.6),
  30 (11.6 → 20.5), 31 (6.9 → 18.6) and 32 (2.3 → 13.3).
- Database-backed properties run at `max_examples=100` with the world built once in a module-scoped
  fixture and the generated input varying inside the example, the technique
  `tests/test_prop_creator_isolation.py` already uses. Pure properties (2, 8, 19, 23) run at 300 with no
  database. Three run lower with the count and the reason in the docstring: 22 at 30 (two real
  connections per example), 32 at 10 (a full `migrate.run()` per example), 14 at 25 (a seeded retention
  corpus). Every database-backed property carries `deadline=None` and
  `suppress_health_check=[function_scoped_fixture, too_slow]`, because a hypothesis deadline measures a
  round trip to PostgreSQL.
- Properties 1, 10, 12, 13 and 17 are stateful: they generate an operation list and assert the invariant
  **after every step**, so the shrinker reports the shortest sequence that breaks it. That is the whole
  value for Property 1 — "two owners" is never a single transition's fault.
- `check_group_action` and `check_action` return a `Decision`, not a bool, and tests assert on
  `(ok, status, message)` together so a refusal that is right for the wrong reason fails. Every
  "SHALL leave X unchanged" criterion is asserted as a snapshot comparison over the affected row sets,
  which is what catches a handler that refuses *after* writing.
- **Verify the module, not the suite.** Roughly 50 ms per connection on this host and `db.q` opens one
  per statement, so a 120-case file is 8 to 15 minutes. Use `pytest tests/test_chat.py`,
  `pytest tests/test_marketplace.py`, a single property file, or
  `python scripts/check_migrations.py` for a schema-only change. The full suite belongs in tasks 12, 23
  and 26 only.
- **The database is WSL.** Start it with `scripts/dev_test_db.sh`, use the DSN it prints rather than
  127.0.0.1 because the WSL2 localhost relay fails intermittently as
  `server closed the connection unexpectedly`, and hold the VM open in a second terminal for the whole
  run because WSL shuts it down when idle and that kills the cluster mid-run.
- Three traps, each a real bug found by a test in this repository: a literal percent in SQL must be
  written `%%` because `db.q` always passes a params tuple; psycopg binds `%s` in SQL **text** order, so
  the placeholder `BODY_SQL` puts in a SELECT expression binds before the WHERE parameters and getting
  it wrong raises nothing; and `%s` as a strftime code is a platform extension absent on Windows.
- Four wiring edits are easy to forget and silently break things, so each is its own sub-task rather
  than an assumption: the router in `main.py` (11.1, 22.1); the module name in `jobs._HANDLER_MODULES`
  (11.2, 22.2) without which no job handler runs; a `nav.PageEntry` with a fresh `order_hint` (11.3,
  22.3) so `tests/test_prop_nav_regression.py` still passes; and every new variable **above** the
  generated marker in `.env.example` (11.4, 22.4) because `scripts/sync_env_example.py --check` runs in
  the suite and rewrites only the block below it. Task 22.4 additionally adds both publication variable
  names to `safe.DECLARED_FIRST_PARTY_ENVS`, without which `safe_detail` raises instead of rendering
  R26.2's explanatory refusal.
- Repository invariants no task may break, all enforced by `tests/test_repo_state.py`:
  `docker-compose.yml` declares exactly five services; every migration matches `^\d{3}_.+\.sql$` and
  contains `IF NOT EXISTS` or `CREATE OR REPLACE`; `001`–`004` stay byte-identical to their pinned
  SHA-256 digests; and both generator `--check` scripts pass.
- Steering constraints that hold across every task: `require_role` on every page and form handler; the
  organisation from `orgs.require_org()` and never from a parameter; no change to the scrypt parameters,
  the login throttling limits or the same-origin check; no compliance or approval bypass; claims only
  from `product_facts.json`; no profit, return or win-rate claims anywhere; no secret printed, logged or
  committed; schema changes only as new numbered idempotent files; every route handler a plain `def`
  because `db` is blocking psycopg; and no package added to `growth_api/requirements.txt`.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0,  "tasks": ["1.1", "2.1"] },
    { "id": 1,  "tasks": ["1.2", "2.2"] },
    { "id": 2,  "tasks": ["1.3", "2.3", "3.1"] },
    { "id": 3,  "tasks": ["3.2"] },
    { "id": 4,  "tasks": ["3.3", "3.4", "4.1"] },
    { "id": 5,  "tasks": ["4.2"] },
    { "id": 6,  "tasks": ["4.3"] },
    { "id": 7,  "tasks": ["4.4", "5.1"] },
    { "id": 8,  "tasks": ["5.2"] },
    { "id": 9,  "tasks": ["5.3", "6.1"] },
    { "id": 10, "tasks": ["5.4", "6.2"] },
    { "id": 11, "tasks": ["6.3"] },
    { "id": 12, "tasks": ["6.4", "6.5", "6.6", "6.7", "6.8", "6.9", "7.1"] },
    { "id": 13, "tasks": ["6.10", "7.2", "8.1"] },
    { "id": 14, "tasks": ["8.2"] },
    { "id": 15, "tasks": ["8.3"] },
    { "id": 16, "tasks": ["8.4"] },
    { "id": 17, "tasks": ["8.5"] },
    { "id": 18, "tasks": ["8.6", "8.7", "8.8", "8.9", "8.10", "8.11", "9.1"] },
    { "id": 19, "tasks": ["9.2", "9.3", "10.1"] },
    { "id": 20, "tasks": ["10.2"] },
    { "id": 21, "tasks": ["10.3", "10.4", "10.5", "11.1"] },
    { "id": 22, "tasks": ["11.2", "11.3", "11.4"] },
    { "id": 23, "tasks": ["11.5", "11.6", "11.7", "13.1"] },
    { "id": 24, "tasks": ["13.2"] },
    { "id": 25, "tasks": ["13.3", "14.1"] },
    { "id": 26, "tasks": ["14.2"] },
    { "id": 27, "tasks": ["14.3", "15.1"] },
    { "id": 28, "tasks": ["15.2", "16.1"] },
    { "id": 29, "tasks": ["16.2"] },
    { "id": 30, "tasks": ["16.3"] },
    { "id": 31, "tasks": ["16.4"] },
    { "id": 32, "tasks": ["16.5", "16.6", "16.7", "17.1"] },
    { "id": 33, "tasks": ["17.2", "18.1"] },
    { "id": 34, "tasks": ["18.2"] },
    { "id": 35, "tasks": ["18.3", "18.4", "18.5", "18.6", "19.1"] },
    { "id": 36, "tasks": ["18.7", "19.2"] },
    { "id": 37, "tasks": ["19.3"] },
    { "id": 38, "tasks": ["19.4", "19.5", "19.6", "20.1"] },
    { "id": 39, "tasks": ["20.2"] },
    { "id": 40, "tasks": ["20.3"] },
    { "id": 41, "tasks": ["20.4", "20.5", "20.6", "21.1"] },
    { "id": 42, "tasks": ["21.2", "21.3", "22.1"] },
    { "id": 43, "tasks": ["22.2", "22.3", "22.4"] },
    { "id": 44, "tasks": ["22.5", "22.6", "24.1"] },
    { "id": 45, "tasks": ["24.2", "25.1"] },
    { "id": 46, "tasks": ["24.3", "25.2"] },
    { "id": 47, "tasks": ["25.3"] }
  ]
}
```
