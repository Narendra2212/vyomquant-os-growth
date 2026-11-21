-- v12: shared infrastructure for the Growth OS expansion -- organisations, the durable job
-- queue, and the central notification store.
--
-- Strictly additive, under the same constraint every file here carries: migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, inside one advisory lock and one transaction.
-- So every statement below is written to be a no-op on its second and ten-thousandth
-- application, and nothing an earlier file reads is dropped.
--
-- Nothing in this file depends on 005-011. It is ordered after them only by its number.

-- ---------------------------------------------------------------------------------------------
-- organisations
-- ---------------------------------------------------------------------------------------------
-- The isolation boundary for everything added from this file onward.
--
-- Growth OS began as one company's back office: users, contacts, drafts, affiliates, payments
-- and commissions are all global, and 010_views.sql aggregates over them without a predicate.
-- Retrofitting an organisation column onto those tables means rewriting the commission
-- uniqueness indexes and every view, which is a project with its own reconciliation plan and
-- not a column addition.
--
-- What this file does instead: every *new* table carries org_id NOT NULL, every new query
-- filters on it, and row id 1 is the existing organisation. That makes the new modules
-- isolated and the isolation testable, and leaves the money core alone.
--
-- Being exact about what that buys: it is tenant-ready, not multi-tenant. A second
-- organisation's users would still see the first organisation's contacts and revenue through
-- the pre-existing pages. docs/growth-os-expansion.md records this as blocker B1.
CREATE TABLE IF NOT EXISTS organisations (
  id         BIGSERIAL PRIMARY KEY,
  name       TEXT NOT NULL,
  slug       TEXT NOT NULL UNIQUE,
  active     BOOLEAN NOT NULL DEFAULT true,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The home organisation. Pinned to id 1 because users.org_id defaults to 1 and a default
-- pointing at a row that might not exist is a foreign-key violation on the first insert.
INSERT INTO organisations (id, name, slug)
VALUES (1, 'VyomQuant', 'vyomquant')
ON CONFLICT (id) DO NOTHING;

-- An explicit id above leaves the sequence at 1, so the next organisation created without one
-- would collide. GREATEST guards the empty case, which cannot happen after the insert but
-- costs nothing and makes the statement correct in isolation.
SELECT setval(
  pg_get_serial_sequence('organisations', 'id'),
  GREATEST(coalesce((SELECT max(id) FROM organisations), 1), 1)
);

-- ---------------------------------------------------------------------------------------------
-- users: organisation membership and the manager rank
-- ---------------------------------------------------------------------------------------------
-- NOT NULL DEFAULT 1 inline is the fast path: since PostgreSQL 11 that is a metadata-only
-- change, so the table is not rewritten. Every existing user belongs to the home organisation,
-- which is true rather than convenient -- there has only ever been one.
ALTER TABLE users
  ADD COLUMN IF NOT EXISTS org_id BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id);

-- The convergence path, as separate statements: ADD COLUMN IF NOT EXISTS is skipped entirely
-- once the column exists, so on a database where an earlier revision of this file added it
-- bare, only these repair it.
ALTER TABLE users ALTER COLUMN org_id SET DEFAULT 1;
UPDATE users SET org_id = 1 WHERE org_id IS NULL;
ALTER TABLE users ALTER COLUMN org_id SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_users_org ON users (org_id, active);

-- 'manager' joins the role vocabulary between editor and admin: it manages task workflows for
-- permitted teams without reaching payouts or team management. DROP IF EXISTS then ADD is how a
-- CHECK is made idempotent; 004 declared this constraint and 004 is SHA-pinned, so the
-- replacement has to live here.
--
-- The name is the one PostgreSQL generated for the inline CHECK in 004. Dropping by that name
-- is safe because ADD CONSTRAINT below recreates it under the same name, so the second
-- application drops what the first created.
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check
  CHECK (role IN ('owner', 'admin', 'manager', 'editor', 'viewer'));

-- ---------------------------------------------------------------------------------------------
-- jobs: the durable background queue
-- ---------------------------------------------------------------------------------------------
-- Deadline warnings, media conversion and publishing all need work that survives a restart,
-- retries on failure, and cannot run twice. n8n is the only scheduler in this architecture and
-- main.py is explicit that it "schedules and triggers; this service holds the logic", so the
-- queue is a table here and n8n drives a tick endpoint. That adds no broker, no Redis and no
-- sixth Compose service -- test_repo_state.py asserts Compose declares exactly five.
--
-- Claiming uses FOR UPDATE SKIP LOCKED in a single statement (see jobs.claim), because db.q
-- opens, commits and closes a connection per statement: there is no transaction for a
-- caller-side claim to live in, so the claim has to be one round trip.
CREATE TABLE IF NOT EXISTS jobs (
  id              BIGSERIAL PRIMARY KEY,
  org_id          BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  kind            TEXT NOT NULL,
  payload         JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- The duplicate-work guard. A caller that can compute a stable name for the work it wants
  -- done passes one, and the partial unique index below makes a second enqueue a no-op. This
  -- is what stops a retried publish from creating a second post.
  idempotency_key TEXT,
  status          TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  max_attempts    INTEGER NOT NULL DEFAULT 5,
  run_after       TIMESTAMPTZ NOT NULL DEFAULT now(),
  locked_at       TIMESTAMPTZ,
  locked_by       TEXT,
  last_error      TEXT,
  result          JSONB,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Partial, so the many rows that carry no key do not collide with each other on NULL.
CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_idempotency
  ON jobs (idempotency_key) WHERE idempotency_key IS NOT NULL;

-- The claim query's index: queued rows in run_after order. Partial, because a queue's
-- interesting rows are a shrinking minority of a growing table.
CREATE INDEX IF NOT EXISTS idx_jobs_claimable
  ON jobs (run_after, id) WHERE status = 'queued';

CREATE INDEX IF NOT EXISTS idx_jobs_kind_status ON jobs (kind, status, created_at DESC);

-- A row stuck in 'running' is a job whose process died mid-flight. The reaper (jobs.reap)
-- returns it to 'queued' once its lock is older than the lease, and this index is what makes
-- that sweep cheap.
CREATE INDEX IF NOT EXISTS idx_jobs_stuck
  ON jobs (locked_at) WHERE status = 'running';

-- ---------------------------------------------------------------------------------------------
-- notifications
-- ---------------------------------------------------------------------------------------------
-- One store for all four modules, keyed to a user. category is the coarse bucket a preference
-- is expressed against; kind is the specific event, kept separate so a new event type does not
-- need a new preference row for every user.
CREATE TABLE IF NOT EXISTS notifications (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  category    TEXT NOT NULL CHECK (category IN ('task', 'chat', 'content', 'marketplace', 'system')),
  kind        TEXT NOT NULL,
  title       TEXT NOT NULL,
  body        TEXT NOT NULL DEFAULT '',
  link        TEXT,
  entity_type TEXT,
  entity_id   TEXT,
  -- Redundant-delivery guard (requirement 6: "prevent redundant notification delivery"). A
  -- caller that would be correct to send at most once passes a stable key -- a deadline warning
  -- names the task and the threshold -- and the partial unique index makes the second insert a
  -- no-op. Without this, a job tick that runs twice warns twice.
  dedupe_key  TEXT,
  email_state TEXT NOT NULL DEFAULT 'skipped'
              CHECK (email_state IN ('skipped', 'queued', 'sent', 'failed')),
  read_at     TIMESTAMPTZ,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_dedupe
  ON notifications (dedupe_key) WHERE dedupe_key IS NOT NULL;

-- The inbox query: one user's rows, unread first, newest first.
CREATE INDEX IF NOT EXISTS idx_notifications_inbox
  ON notifications (user_id, created_at DESC);

-- The unread badge renders on every page, so its count must not scan the user's history.
CREATE INDEX IF NOT EXISTS idx_notifications_unread
  ON notifications (user_id) WHERE read_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_notifications_entity
  ON notifications (org_id, entity_type, entity_id);

-- Per-user, per-category delivery choice. A missing row means the defaults in notify.py apply,
-- so a new user needs no rows written and a new category needs no backfill.
CREATE TABLE IF NOT EXISTS notification_preferences (
  user_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  category   TEXT NOT NULL CHECK (category IN ('task', 'chat', 'content', 'marketplace', 'system')),
  in_app     BOOLEAN NOT NULL DEFAULT true,
  email      BOOLEAN NOT NULL DEFAULT false,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, category)
);
