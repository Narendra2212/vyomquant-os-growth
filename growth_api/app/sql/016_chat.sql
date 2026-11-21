-- v16: organisational group chat. Ten tables here, five more in 017, all
-- organisation-scoped (R29.4), all additive (R29.1), every statement a no-op on re-application
-- (R29.2) because migrate.py runs this file on every startup.

-- ----------------------------------------------------------------------------------------
-- organisations: the two chat policy values (R3.12, R16.5, A7, A10)
-- ----------------------------------------------------------------------------------------
-- Policy, not deployment configuration, so it lives on the organisation where a change has an
-- actor and an audit row -- the judgement 015 already made for auto_publish_enabled. Both
-- default to the safe value: transfer off (A10), retention at the shorter end of the accepted
-- range rather than the longer.
ALTER TABLE organisations
  ADD COLUMN IF NOT EXISTS chat_ownership_transfer_enabled BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS chat_retention_days             INTEGER NOT NULL DEFAULT 365;

ALTER TABLE organisations ALTER COLUMN chat_ownership_transfer_enabled SET DEFAULT false;
ALTER TABLE organisations ALTER COLUMN chat_retention_days             SET DEFAULT 365;
UPDATE organisations SET chat_ownership_transfer_enabled = false
 WHERE chat_ownership_transfer_enabled IS NULL;
UPDATE organisations SET chat_retention_days = 365 WHERE chat_retention_days IS NULL;
ALTER TABLE organisations ALTER COLUMN chat_ownership_transfer_enabled SET NOT NULL;
ALTER TABLE organisations ALTER COLUMN chat_retention_days             SET NOT NULL;

-- R16.6 in SQL rather than in Python: the accepted range is a property of the column, so a
-- future settings screen, a migration or a psql session cannot write 7 days.
ALTER TABLE organisations DROP CONSTRAINT IF EXISTS organisations_chat_retention_range;
ALTER TABLE organisations ADD CONSTRAINT organisations_chat_retention_range
  CHECK (chat_retention_days BETWEEN 30 AND 3650);

-- ----------------------------------------------------------------------------------------
-- chat_groups (R1, R16)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_groups (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  name          TEXT NOT NULL,
  description   TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'archived', 'deleted')),          -- Group_Status
  -- The recorded Group_Owner. NOT NULL is half of R3.2: a group cannot exist holding zero
  -- owners, whatever happens to the membership rows.
  owner_user_id BIGINT NOT NULL REFERENCES users(id),
  created_by    BIGINT REFERENCES users(id),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  archived_at   TIMESTAMPTZ,
  deleted_at    TIMESTAMPTZ,
  deleted_by    BIGINT REFERENCES users(id),
  -- Set by the Retention_Sweep when the Deletion_Grace_Period has elapsed and the content is
  -- gone (R16.4). Distinct from deleted_at, because "deleted and recoverable" and "deleted and
  -- purged" are different answers to a Platform_Owner asking to restore it.
  purged_at     TIMESTAMPTZ,
  CONSTRAINT chat_groups_name_len CHECK (char_length(btrim(name)) BETWEEN 1 AND 80),  -- R1.2
  CONSTRAINT chat_groups_desc_len CHECK (char_length(description) <= 500),             -- R1.5
  -- R16.3 as an invariant: a deleted group always carries its deletion timestamp, and a row
  -- carrying one is always deleted. The grace-period arithmetic in R4.5 reads deleted_at, so a
  -- status and a stamp that disagree would make a group either unrestorable or immortal.
  CONSTRAINT chat_groups_deleted_stamp CHECK ((status = 'deleted') = (deleted_at IS NOT NULL)),
  -- Not redundant with the primary key: it is the target of the composite foreign keys below,
  -- which is how every child row's org_id is held equal to its group's.
  CONSTRAINT uq_chat_groups_org_id UNIQUE (org_id, id)
);

-- R1.4 in SQL. The expression index is the rule: case-folded, whitespace-trimmed uniqueness
-- within the organisation, over active and archived groups only, so deleting a group frees its
-- name. A read-then-insert check in Python would pass twice under concurrency.
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_groups_name
  ON chat_groups (org_id, lower(btrim(name)))
  WHERE status IN ('active', 'archived');

CREATE INDEX IF NOT EXISTS idx_chat_groups_oversight ON chat_groups (org_id, status, id DESC);
CREATE INDEX IF NOT EXISTS idx_chat_groups_creator   ON chat_groups (created_by, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_groups_purge     ON chat_groups (deleted_at)
  WHERE status = 'deleted' AND purged_at IS NULL;

-- ----------------------------------------------------------------------------------------
-- chat_group_members (R2, R3)
-- ----------------------------------------------------------------------------------------
-- A membership interval, not a flag: `ended_at` is what R2.4 sets, R2.5 reads and A11 relies
-- on, and a second row for a re-added user (R2.6) is how the history of who was in the group
-- when stays answerable.
CREATE TABLE IF NOT EXISTS chat_group_members (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id   BIGINT NOT NULL,
  user_id    BIGINT NOT NULL REFERENCES users(id),
  group_role TEXT NOT NULL DEFAULT 'member'
             CHECK (group_role IN ('owner', 'administrator', 'member')),      -- R3.1
  -- added_by and added_at exist so R15.5's "100 memberships per hour per user" is one indexed
  -- count over this table rather than a counter somebody has to keep.
  added_by   BIGINT REFERENCES users(id),
  added_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  ended_at   TIMESTAMPTZ,
  ended_by   BIGINT REFERENCES users(id),
  CONSTRAINT chat_members_end_order CHECK (ended_at IS NULL OR ended_at >= added_at),
  -- One foreign key to the group, not two. The composite form implies the group exists *and*
  -- holds this row's organisation equal to its group's, so a second single-column
  -- `REFERENCES chat_groups(id)` would add a check to every insert and assert nothing new.
  -- Every child table below follows the same rule.
  CONSTRAINT chat_members_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);

-- One live membership per user per group. Makes "add a member twice" a database error rather
-- than two rows that disagree about a role.
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_members_live
  ON chat_group_members (group_id, user_id) WHERE ended_at IS NULL;

-- The other half of R3.2, and the reason the ownership rules cannot be got wrong quietly: at
-- most one live `owner` membership per group, enforced by the index rather than by the writer.
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_members_one_owner
  ON chat_group_members (group_id) WHERE group_role = 'owner' AND ended_at IS NULL;

-- Serves the group list (R1.9), the chat badge (R11.4) and the membership subquery in search
-- (R13.1): "the groups this user is live in" is a one-column range scan.
CREATE INDEX IF NOT EXISTS idx_chat_members_user
  ON chat_group_members (user_id, group_id) WHERE ended_at IS NULL;

-- Serves the member list (R2.10) and the live member count (R1.10, R2.7).
CREATE INDEX IF NOT EXISTS idx_chat_members_group
  ON chat_group_members (group_id, group_role) WHERE ended_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_chat_members_added_by
  ON chat_group_members (added_by, added_at DESC);                            -- R15.5

-- ----------------------------------------------------------------------------------------
-- chat_group_capabilities (R3.3, R3.5, R3.6, R3.17)
-- ----------------------------------------------------------------------------------------
-- A row per granted capability rather than a TEXT[] on the membership, for three reasons: the
-- CHECK closes the vocabulary at exactly four values (R3.3) where an array would need a
-- function to constrain its elements; the unique index makes "1 to 4 distinct values" (R3.5)
-- true by construction rather than by a Python set(); and the grant carries its own granter and
-- timestamp, which R3.5 requires and an array cannot hold.
CREATE TABLE IF NOT EXISTS chat_group_capabilities (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id   BIGINT NOT NULL,
  user_id    BIGINT NOT NULL REFERENCES users(id),
  capability TEXT NOT NULL CHECK (capability IN ('manage_members', 'manage_settings',
                                                 'moderate_messages', 'pin_messages')),
  granted_by BIGINT REFERENCES users(id),
  granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT chat_caps_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_caps
  ON chat_group_capabilities (group_id, user_id, capability);
-- Serves capabilities_of(), which runs on every request that touches a group.
CREATE INDEX IF NOT EXISTS idx_chat_caps_member
  ON chat_group_capabilities (group_id, user_id);

-- ----------------------------------------------------------------------------------------
-- chat_messages (R5, R6, R7, R9, R10, R13, R16)
-- ----------------------------------------------------------------------------------------
-- The hot table. Four nullable timestamp pairs rather than one status column, because deleted,
-- removed and purged are three different facts with three different readerships (see
-- "Chat body masking" above), and a single status would have to be widened every time a fourth
-- appears.
CREATE TABLE IF NOT EXISTS chat_messages (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id       BIGINT NOT NULL,
  author_id      BIGINT NOT NULL REFERENCES users(id),
  body           TEXT NOT NULL DEFAULT '',
  reply_to_id    BIGINT,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),                          -- R5.1 db clock
  edited_at      TIMESTAMPTZ,
  edited_by      BIGINT REFERENCES users(id),
  deleted_at     TIMESTAMPTZ,
  deleted_by     BIGINT REFERENCES users(id),
  removed_at     TIMESTAMPTZ,
  removed_by     BIGINT REFERENCES users(id),
  removal_reason TEXT NOT NULL DEFAULT '',
  purged_at      TIMESTAMPTZ,
  CONSTRAINT chat_messages_body_len CHECK (char_length(body) <= 4000),        -- R5.3
  -- R7.2 in SQL: a moderation removal cannot exist without the reason the author is owed. The
  -- Python check produces the 400 with the message; this stops a removal row being written any
  -- other way.
  CONSTRAINT chat_messages_removal_reason
    CHECK (removed_at IS NULL OR char_length(btrim(removal_reason)) >= 10),
  -- The poll index, declared as a constraint because it is also a foreign key target. See the
  -- index notes below.
  CONSTRAINT uq_chat_messages_group_id UNIQUE (group_id, id),
  CONSTRAINT chat_messages_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE,
  -- R9.2 in SQL. A reply reference naming a message in another group -- or another
  -- organisation, which is the same thing once the previous constraint holds -- is not refused
  -- by a Python lookup that somebody can forget to write; it is unwritable. NULL reply_to_id
  -- skips the check under MATCH SIMPLE, which is what makes a non-reply legal.
  --
  -- No referential action, deliberately. Nothing in the application hard-deletes a message:
  -- R6.6 and R16.7 both retain the row. The only path that removes one is the cascade from a
  -- purged group, which removes the parent and the reply in the same statement, where a NO
  -- ACTION check is satisfied at statement end. ON DELETE SET NULL was considered and rejected:
  -- it would silently sever a reply from its parent, which is R9.5's placeholder case handled
  -- by losing the evidence instead of rendering it.
  CONSTRAINT chat_messages_reply_same_group
    FOREIGN KEY (group_id, reply_to_id) REFERENCES chat_messages (group_id, id)
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_author_recent
  ON chat_messages (author_id, created_at DESC);                              -- R15.1, R15.2, R15.6
CREATE INDEX IF NOT EXISTS idx_chat_messages_retention
  ON chat_messages (org_id, created_at) WHERE purged_at IS NULL;              -- R16.7
CREATE INDEX IF NOT EXISTS idx_chat_messages_reply
  ON chat_messages (reply_to_id) WHERE reply_to_id IS NOT NULL;               -- R9.3, R9.4

-- ----------------------------------------------------------------------------------------
-- chat_message_revisions (R6.3, R16.7)
-- ----------------------------------------------------------------------------------------
-- A message child rather than a group child, so its foreign key is the plain single-column one:
-- pairing its org_id with the message's would need a second unique index on (org_id, id) over
-- the largest table in the schema, and the message's own organisation is already held equal to
-- its group's by the constraint above. `chat_reactions` is the same case.
CREATE TABLE IF NOT EXISTS chat_message_revisions (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  message_id    BIGINT NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
  previous_body TEXT NOT NULL,
  edited_by     BIGINT REFERENCES users(id),
  edited_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  purged_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_chat_revisions_message
  ON chat_message_revisions (message_id, edited_at);

-- ----------------------------------------------------------------------------------------
-- chat_attachments (R8)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_attachments (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id    BIGINT NOT NULL,
  message_id  BIGINT NOT NULL,
  -- 1..5, which is R8.5 in SQL: with the unique index below, a sixth attachment has no legal
  -- seq to take. The ordinal is also the render order, which the poll fragment needs.
  seq         SMALLINT NOT NULL,
  uploader_id BIGINT NOT NULL REFERENCES users(id),
  filename    TEXT NOT NULL,               -- storage.safe_filename output, display only
  mime        TEXT NOT NULL,               -- from storage.check_type, never from the request
  bytes       BIGINT NOT NULL,
  sha256      TEXT NOT NULL,
  storage_key TEXT NOT NULL,               -- storage.build_key output (R14.10)
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  purged_at   TIMESTAMPTZ,
  CONSTRAINT chat_attachments_seq_cap CHECK (seq BETWEEN 1 AND 5),            -- R8.5
  CONSTRAINT chat_attachments_bytes   CHECK (bytes >= 0),
  CONSTRAINT chat_attachments_sha     CHECK (sha256 ~ '^[0-9a-f]{64}$'),      -- R8.6
  CONSTRAINT chat_attachments_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE,
  -- The attachment's group equals its message's group, so R8.10's request-time membership
  -- check can trust `group_id` on this row rather than joining back through the message.
  CONSTRAINT chat_attachments_message FOREIGN KEY (group_id, message_id)
    REFERENCES chat_messages (group_id, id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_seq
  ON chat_attachments (message_id, seq);
CREATE INDEX IF NOT EXISTS idx_chat_attachments_uploader
  ON chat_attachments (uploader_id, created_at DESC);                         -- R15.3
CREATE INDEX IF NOT EXISTS idx_chat_attachments_purge
  ON chat_attachments (org_id, created_at) WHERE purged_at IS NULL;           -- R16.7

-- ----------------------------------------------------------------------------------------
-- chat_reactions (R9.6-R9.10)
-- ----------------------------------------------------------------------------------------
-- The primary key *is* R9.7: at most one reaction per key per user per message. The toggle of
-- R9.8 is then a DELETE-or-INSERT against a key that cannot be duplicated, so two simultaneous
-- taps cannot leave two rows.
CREATE TABLE IF NOT EXISTS chat_reactions (
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  message_id   BIGINT NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
  user_id      BIGINT NOT NULL REFERENCES users(id),
  reaction_key TEXT NOT NULL CHECK (reaction_key IN ('up', 'down', 'heart', 'celebrate',
                                                     'eyes', 'question')),    -- R9.6
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (message_id, user_id, reaction_key)
);
CREATE INDEX IF NOT EXISTS idx_chat_reactions_message
  ON chat_reactions (message_id, reaction_key);                               -- R9.10

-- ----------------------------------------------------------------------------------------
-- chat_pins (R9.11-R9.13)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_pins (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id   BIGINT NOT NULL,
  message_id BIGINT NOT NULL,
  pinned_by  BIGINT NOT NULL REFERENCES users(id),
  pinned_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT chat_pins_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE,
  -- R9.11 in SQL: a pin cannot name a message from another group.
  CONSTRAINT chat_pins_message FOREIGN KEY (group_id, message_id)
    REFERENCES chat_messages (group_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_pins ON chat_pins (group_id, message_id);
CREATE INDEX IF NOT EXISTS idx_chat_pins_group ON chat_pins (group_id, pinned_at DESC);

-- ----------------------------------------------------------------------------------------
-- chat_read_positions (R11, A4)
-- ----------------------------------------------------------------------------------------
-- One row per member per group, which is R11.1 as a primary key, and A4's whole argument: the
-- unread count and the per-message read receipts are both derived from this one set, so they
-- cannot disagree with each other.
CREATE TABLE IF NOT EXISTS chat_read_positions (
  org_id               BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id             BIGINT NOT NULL,
  user_id              BIGINT NOT NULL REFERENCES users(id),
  last_read_message_id BIGINT NOT NULL DEFAULT 0,
  updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (group_id, user_id),
  CONSTRAINT chat_read_positions_nonneg CHECK (last_read_message_id >= 0),
  CONSTRAINT chat_read_positions_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);
-- Serves the badge (R11.4): every position this user holds, in one range scan.
CREATE INDEX IF NOT EXISTS idx_chat_read_positions_user
  ON chat_read_positions (user_id, group_id);

-- ----------------------------------------------------------------------------------------
-- chat_oversight_reads (R4.2, R4.3)
-- ----------------------------------------------------------------------------------------
-- A projection of the `chat_oversight_read` audit rows, written in the same transaction as the
-- audit row by the single writer `record_oversight_read`.
--
-- Why both. R4.2 requires the audit row and R29.10 requires it to go through `auth.audit`, so
-- the audit row is not optional. R4.3 then requires a *member-facing* 90-day count per group,
-- and audit_log holds the group only inside a free-text `target`. Deriving a disclosure screen
-- by pattern-matching that string would make the audit message format load-bearing for a
-- member-visible number, and the first harmless edit to it would silently zero the count. The
-- cost of the projection is one extra row; the cost of not having it is a disclosure that
-- breaks without failing.
CREATE TABLE IF NOT EXISTS chat_oversight_reads (
  id       BIGSERIAL PRIMARY KEY,
  org_id   BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id BIGINT NOT NULL,
  user_id  BIGINT NOT NULL REFERENCES users(id),
  at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT chat_oversight_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chat_oversight_group
  ON chat_oversight_reads (group_id, at DESC);

-- ----------------------------------------------------------------------------------------
-- search support (R13.2, R13.4)
-- ----------------------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Guarded, not bare: see the idempotency table. A cluster where the extension cannot be created
-- must still start.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
    CREATE INDEX IF NOT EXISTS gin_chat_messages_body_trgm
      ON chat_messages USING gin (body gin_trgm_ops);
    CREATE INDEX IF NOT EXISTS gin_chat_attachments_filename_trgm
      ON chat_attachments USING gin (filename gin_trgm_ops);
  END IF;
END $$;
