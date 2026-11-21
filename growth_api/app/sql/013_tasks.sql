-- v13: task management -- assignment, acceptance, progress, review and the deadline sweep.
--
-- Additive and idempotent, under the constraint every file here carries: migrate.py executes
-- all of them on every startup, so each statement must be a no-op the second time.
--
-- Two modelling decisions are recorded here rather than in a design document, because both
-- are easy to "fix" into a bug by someone reading the requirement list alone.
--
-- 1. There is no `ref` column. The requirement asks that every task carry a unique id, and
--    `tasks.id` is that id. A second human-readable column would need a second write after the
--    insert (the value depends on the generated id), could drift from it, and would add a
--    uniqueness constraint that says nothing the primary key does not already say. The display
--    form `VQT-00041` is rendered from the id.
--
-- 2. There is no 'overdue' status. Overdue is `due_at < now()` over a non-terminal status: a
--    predicate that is correct the instant the deadline passes, with no job having run. Storing
--    it would need a writer, and a writer that stamps 'overdue' over 'submitted_for_review'
--    destroys the real state -- the thing an administrator needs in order to act.

-- ---------------------------------------------------------------------------------------------
-- tasks
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tasks (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  title          TEXT NOT NULL,
  description    TEXT NOT NULL DEFAULT '',
  -- Kept apart from `description` because they have different audiences: the description says
  -- what the work is, `instructions` says how this organisation wants it done, and
  -- `deliverables` is what review will be measured against.
  instructions   TEXT NOT NULL DEFAULT '',
  deliverables   TEXT NOT NULL DEFAULT '',
  priority       TEXT NOT NULL DEFAULT 'medium'
                 CHECK (priority IN ('low', 'medium', 'high', 'critical')),
  status         TEXT NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft', 'awaiting_acceptance', 'accepted', 'in_progress',
                                   'on_hold', 'blocked', 'submitted_for_review',
                                   'changes_requested', 'approved', 'rejected', 'revoked',
                                   'cancelled')),
  -- Free text rather than a foreign key to a departments table. The requirement lists
  -- "department, project, team, or business function" as alternatives for the same field, and
  -- no such table exists; four lookup tables for a label the organisation has not standardised
  -- yet would be four empty tables. Promote it when there is a real taxonomy to reference.
  category       TEXT,
  start_on       DATE,
  due_at         TIMESTAMPTZ,
  estimate_hours NUMERIC(7, 2) CHECK (estimate_hours IS NULL OR estimate_hours >= 0),
  progress_pct   INTEGER NOT NULL DEFAULT 0 CHECK (progress_pct BETWEEN 0 AND 100),
  -- What the task hangs off, when it hangs off something: a draft, a content batch, a launch
  -- platform, a strategy submission. A loose (kind, id) pair rather than six nullable foreign
  -- keys, because the set of linkable things grows with every module and a nullable FK per
  -- module is a schema change per module. The trade is a referential check the database cannot
  -- make, so `tasks.link_label()` resolves the target and renders "no longer available" rather
  -- than assuming the row is there.
  link_kind      TEXT,
  link_id        TEXT,
  created_by     BIGINT NOT NULL REFERENCES users(id),
  -- The acceptance decision's reason, and the review decision's. Separate columns because a
  -- task can be declined once, reassigned, and then rejected at review, and collapsing them
  -- would lose the first.
  decline_reason TEXT,
  review_note    TEXT,
  submitted_at   TIMESTAMPTZ,
  decided_at     TIMESTAMPTZ,
  decided_by     BIGINT REFERENCES users(id),
  closed_at      TIMESTAMPTZ,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The administration dashboard's default sort and the organisation predicate together.
CREATE INDEX IF NOT EXISTS idx_tasks_org_status ON tasks (org_id, status, due_at);
-- The deadline sweep: non-terminal tasks with a deadline, in deadline order. Partial, because
-- closed tasks accumulate without limit and none of them can become overdue.
CREATE INDEX IF NOT EXISTS idx_tasks_due
  ON tasks (due_at)
  WHERE due_at IS NOT NULL
    AND status NOT IN ('approved', 'rejected', 'revoked', 'cancelled', 'draft');
CREATE INDEX IF NOT EXISTS idx_tasks_creator ON tasks (org_id, created_by, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_link ON tasks (org_id, link_kind, link_id);

-- ---------------------------------------------------------------------------------------------
-- task_assignees
-- ---------------------------------------------------------------------------------------------
-- A task can be assigned to several people (requirement 2.1), so assignment is a table and not
-- a column. `role` distinguishes the person answerable for the task from people helping with
-- it: 'holder' is who submits it for review, 'collaborator' can post updates.
--
-- accepted_at and declined_at are both nullable and mutually exclusive in practice. Not a
-- single `decision` column, because the timestamps are what the activity timeline reads, and a
-- status enum would need the timestamps anyway.
CREATE TABLE IF NOT EXISTS task_assignees (
  task_id        BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  user_id        BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role           TEXT NOT NULL DEFAULT 'holder' CHECK (role IN ('holder', 'collaborator')),
  accepted_at    TIMESTAMPTZ,
  declined_at    TIMESTAMPTZ,
  decline_reason TEXT,
  added_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  added_by       BIGINT REFERENCES users(id),
  -- Set when a reassignment takes the task away from this person. The row is kept rather than
  -- deleted, because the requirement is explicit that revoking a task must not erase its
  -- history, and who held it is part of that history.
  removed_at     TIMESTAMPTZ,
  PRIMARY KEY (task_id, user_id)
);

-- "My tasks" for one user: their live assignments in deadline order.
CREATE INDEX IF NOT EXISTS idx_task_assignees_user
  ON task_assignees (user_id, removed_at, task_id);

-- ---------------------------------------------------------------------------------------------
-- task_updates
-- ---------------------------------------------------------------------------------------------
-- The activity timeline. Append-only by contract: nothing in the application issues an UPDATE
-- or DELETE against this table, which is what makes "do not overwrite historical updates"
-- (requirement 2.3) a property of the code rather than a convention.
--
-- A status change writes a row here *and* a row in task_status_history. That is not duplication
-- of the same fact for two readers: the timeline needs the change interleaved with notes and
-- attachments in one chronological list, and the history needs to be the complete, narrow,
-- queryable record of transitions that a report and an audit read. One table would force either
-- a timeline full of rows with no body or a history with free text in it.
CREATE TABLE IF NOT EXISTS task_updates (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id      BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  user_id      BIGINT REFERENCES users(id),
  kind         TEXT NOT NULL
               CHECK (kind IN ('progress', 'note', 'blocker', 'clarification', 'admin_feedback',
                               'status', 'system')),
  body         TEXT NOT NULL DEFAULT '',
  progress_pct INTEGER CHECK (progress_pct IS NULL OR progress_pct BETWEEN 0 AND 100),
  from_status  TEXT,
  to_status    TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_task_updates_task ON task_updates (task_id, created_at, id);

-- ---------------------------------------------------------------------------------------------
-- task_status_history
-- ---------------------------------------------------------------------------------------------
-- Immutable transition record: who moved the task, from what, to what, and why. Survives
-- revocation and rejection by design -- nothing deletes from it, and `tasks` rows are never
-- deleted by the application either.
CREATE TABLE IF NOT EXISTS task_status_history (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id     BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  from_status TEXT,
  to_status   TEXT NOT NULL,
  actor_id    BIGINT REFERENCES users(id),
  reason      TEXT,
  at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_task_status_history_task ON task_status_history (task_id, at);

-- ---------------------------------------------------------------------------------------------
-- task_attachments
-- ---------------------------------------------------------------------------------------------
-- Metadata only; the bytes live where storage.py puts them. `storage_key` is opaque to this
-- table so the same row works for a local-disk backend and an S3 one.
--
-- sha256 is recorded for two reasons: it makes a re-upload of the same evidence detectable, and
-- it is the only way to tell afterwards whether a stored object still matches what was uploaded.
CREATE TABLE IF NOT EXISTS task_attachments (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id     BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  -- The update this file was attached to, when it arrived with one. Null for a file attached to
  -- the task itself at creation time (a reference document rather than evidence).
  update_id   BIGINT REFERENCES task_updates(id) ON DELETE SET NULL,
  filename    TEXT NOT NULL,
  mime        TEXT NOT NULL,
  bytes       BIGINT NOT NULL CHECK (bytes >= 0),
  sha256      TEXT NOT NULL,
  storage_key TEXT NOT NULL,
  uploaded_by BIGINT REFERENCES users(id),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_task_attachments_task ON task_attachments (task_id, created_at);

-- ---------------------------------------------------------------------------------------------
-- task_dependencies
-- ---------------------------------------------------------------------------------------------
-- "This task depends on that one." The self-reference check stops the trivial cycle; longer
-- cycles are rejected in `tasks.add_dependency`, which walks the graph before inserting,
-- because a CHECK constraint cannot see other rows.
CREATE TABLE IF NOT EXISTS task_dependencies (
  task_id       BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  depends_on_id BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  created_by    BIGINT REFERENCES users(id),
  PRIMARY KEY (task_id, depends_on_id),
  CONSTRAINT task_dependencies_not_self CHECK (task_id <> depends_on_id)
);

CREATE INDEX IF NOT EXISTS idx_task_dependencies_reverse ON task_dependencies (depends_on_id);

-- ---------------------------------------------------------------------------------------------
-- task_deadline_alerts
-- ---------------------------------------------------------------------------------------------
-- One row per (task, threshold) the sweep has already acted on. The primary key *is* the
-- de-duplication: the sweep runs every quarter hour and the 24-hour warning is due for a whole
-- quarter of a day, so without this a deadline would be announced ninety-six times.
--
-- Kept separate from `notifications.dedupe_key` rather than relying on it, because the two
-- answer different questions. The notification key stops a second notification reaching a
-- *person*; this stops the sweep doing the work at all -- re-reading the assignee list,
-- re-deciding escalation, re-notifying managers who may have changed since.
CREATE TABLE IF NOT EXISTS task_deadline_alerts (
  task_id   BIGINT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  threshold TEXT NOT NULL,
  due_at    TIMESTAMPTZ NOT NULL,
  sent_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (task_id, threshold, due_at)
);

-- `due_at` is in the key on purpose. Rescheduling a task to a later deadline must re-arm its
-- warnings: a key of (task, threshold) alone would mean a task warned at 24 hours, then
-- postponed by a week, never warns again.
CREATE INDEX IF NOT EXISTS idx_task_deadline_alerts_task ON task_deadline_alerts (task_id);
