-- ---------------------------------------------------------------------------------------------
-- 050 — AI Company OS: agent definitions, task instances, runs, tools, approvals, memory, usage.
--
-- Additive and idempotent: migrate.py executes every file on every startup.
--
-- WHERE THE TRUTH LIVES. `tasks` (013) stays the one task system. `agent_tasks` extends a task row
-- that an AI agent owns, keyed by the same id, and `agent_tasks.state` is the authoritative
-- lifecycle for it. `tasks.status` is a projection written in the same transaction by
-- agents/lifecycle.py, so the human task board and the agent timeline cannot disagree.
-- Dependencies reuse `task_dependencies`; scheduling reuses `jobs`.
--
-- DEFINITION vs INSTANCE vs RUN. A definition is a role. An instance is the one primary owner of
-- one task. A run is one attempt by that instance. Each level has a partial unique index, so
-- "exactly one" is enforced here and not only in Python.
--
-- ROLLBACK. Nothing existing is altered. To remove: set AGENT_RUNTIME_ENABLED=false, then drop the
-- agent_* tables in reverse order of this file. Rows in `tasks` survive (category 'ai-company').
-- ---------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS agent_definitions (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  agent_key     TEXT NOT NULL CHECK (agent_key ~ '^[a-z][a-z0-9_]{2,60}$'),
  name          TEXT NOT NULL,
  department    TEXT NOT NULL,
  mission       TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'retired')),
  version       INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
  autonomy      SMALLINT NOT NULL DEFAULT 1 CHECK (autonomy BETWEEN 0 AND 3),
  config        JSONB NOT NULL,
  prompt_hash   TEXT NOT NULL,
  -- Hash of the shipped definition this row was last seeded from. The seed updates a row only
  -- while `customised` is false, so a founder's change is never overwritten by a deploy.
  seed_hash     TEXT NOT NULL,
  customised    BOOLEAN NOT NULL DEFAULT false,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, agent_key)
);
CREATE INDEX IF NOT EXISTS idx_agent_definitions_dept ON agent_definitions (org_id, department, status);

CREATE TABLE IF NOT EXISTS agent_definition_versions (
  id            BIGSERIAL PRIMARY KEY,
  definition_id BIGINT NOT NULL REFERENCES agent_definitions(id) ON DELETE CASCADE,
  version       INTEGER NOT NULL,
  config        JSONB NOT NULL,
  system_prompt TEXT NOT NULL,
  prompt_hash   TEXT NOT NULL,
  note          TEXT NOT NULL DEFAULT '',
  created_by    BIGINT REFERENCES users(id),      -- NULL: shipped with the code
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (definition_id, version)
);

CREATE TABLE IF NOT EXISTS agent_policy_versions (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  version    INTEGER NOT NULL,
  policy     JSONB NOT NULL,
  note       TEXT NOT NULL DEFAULT '',
  created_by BIGINT REFERENCES users(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, version)
);

-- Kill switches. A row with active = true stops the named scope; 'emergency' stops every write tool.
CREATE TABLE IF NOT EXISTS agent_kill_switches (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  scope      TEXT NOT NULL CHECK (scope IN ('all', 'emergency', 'department', 'agent', 'tool',
                                            'provider', 'workflow')),
  target     TEXT NOT NULL DEFAULT '*',
  active     BOOLEAN NOT NULL DEFAULT true,
  reason     TEXT NOT NULL DEFAULT '',
  changed_by BIGINT REFERENCES users(id),
  changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, scope, target)
);

CREATE TABLE IF NOT EXISTS agent_workflow_runs (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  workflow_key TEXT NOT NULL,
  version      INTEGER NOT NULL DEFAULT 1,
  trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('command', 'schedule', 'event', 'alert',
                                                     'internal')),
  dedupe_key   TEXT,
  root_task_id BIGINT REFERENCES tasks(id),
  entity_kind  TEXT,
  entity_id    TEXT,
  inputs       JSONB NOT NULL DEFAULT '{}'::jsonb,
  status       TEXT NOT NULL DEFAULT 'running'
               CHECK (status IN ('running', 'completed', 'partially_completed', 'failed',
                                 'cancelled', 'needs_human')),
  summary      TEXT NOT NULL DEFAULT '',
  started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at  TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_workflow_dedupe
  ON agent_workflow_runs (org_id, workflow_key, dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_agent_workflow_recent ON agent_workflow_runs (org_id, started_at DESC);

CREATE TABLE IF NOT EXISTS agent_tasks (
  task_id        BIGINT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  parent_task_id BIGINT REFERENCES agent_tasks(task_id),
  root_task_id   BIGINT,
  depth          INTEGER NOT NULL DEFAULT 0 CHECK (depth >= 0),
  workflow_run_id BIGINT REFERENCES agent_workflow_runs(id),
  step_key       TEXT,
  task_type      TEXT NOT NULL,
  state          TEXT NOT NULL DEFAULT 'created' CHECK (state IN (
                   'created', 'classified', 'assigned', 'queued', 'planning', 'executing',
                   'verifying', 'awaiting_approval', 'blocked', 'retry_wait', 'completed',
                   'partially_completed', 'failed', 'cancelled', 'expired', 'needs_human')),
  state_reason   TEXT NOT NULL DEFAULT '',
  execution_mode TEXT NOT NULL DEFAULT 'model' CHECK (execution_mode IN ('model', 'deterministic',
                                                                         'rollup')),
  handler        TEXT,
  objective      TEXT NOT NULL,
  inputs         JSONB NOT NULL DEFAULT '{}'::jsonb,
  acceptance     JSONB NOT NULL DEFAULT '[]'::jsonb,
  -- NULL: no extra restriction. Otherwise effective tools = definition allowlist AND this list.
  tool_grants    JSONB,
  risk           TEXT NOT NULL DEFAULT 'low' CHECK (risk IN ('low', 'medium', 'high', 'critical')),
  data_class     TEXT NOT NULL DEFAULT 'internal' CHECK (data_class IN (
                   'public', 'internal', 'confidential', 'customer_sensitive', 'financial',
                   'credential', 'regulated')),
  source         TEXT NOT NULL DEFAULT 'command',
  dedupe_key     TEXT,
  -- Values the owner must choose from in `flags`; later steps branch on them.
  decision_flags JSONB NOT NULL DEFAULT '[]'::jsonb,
  condition      TEXT,                      -- workflow step condition, evaluated before queueing
  retry_at       TIMESTAMPTZ,
  budget_usd     NUMERIC(12, 4) NOT NULL DEFAULT 0 CHECK (budget_usd >= 0),
  spent_usd      NUMERIC(14, 6) NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),
  deadline_at    TIMESTAMPTZ,
  outcome        JSONB,
  verification   JSONB,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at    TIMESTAMPTZ,
  CHECK (parent_task_id IS NULL OR parent_task_id <> task_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_tasks_dedupe
  ON agent_tasks (org_id, dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_agent_tasks_state ON agent_tasks (org_id, state, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_parent ON agent_tasks (parent_task_id);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_workflow ON agent_tasks (workflow_run_id);

CREATE TABLE IF NOT EXISTS agent_instances (
  id               BIGSERIAL PRIMARY KEY,
  instance_key     UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id          BIGINT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  definition_id    BIGINT NOT NULL REFERENCES agent_definitions(id),
  definition_version INTEGER NOT NULL,
  agent_key        TEXT NOT NULL,
  is_current       BOOLEAN NOT NULL DEFAULT true,
  status           TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'finished', 'superseded')),
  assignment_reason TEXT NOT NULL,
  assigned_by      BIGINT REFERENCES users(id),   -- NULL: the router or a workflow
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  ended_at         TIMESTAMPTZ
);
-- Exactly one primary owner of a task at any moment.
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_instance_current ON agent_instances (task_id) WHERE is_current;
CREATE INDEX IF NOT EXISTS idx_agent_instances_agent ON agent_instances (org_id, agent_key, created_at DESC);

-- Every assignment and reassignment: who, why, from, to. Append-only.
CREATE TABLE IF NOT EXISTS agent_assignments (
  id               BIGSERIAL PRIMARY KEY,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id          BIGINT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  from_instance_id BIGINT REFERENCES agent_instances(id) ON DELETE CASCADE,
  to_instance_id   BIGINT NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
  reason           TEXT NOT NULL,
  actor_id         BIGINT REFERENCES users(id),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_assignments_task ON agent_assignments (task_id, id);

CREATE TABLE IF NOT EXISTS agent_runs (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id        BIGINT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  instance_id    BIGINT NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
  attempt        INTEGER NOT NULL CHECK (attempt >= 1),
  previous_run_id BIGINT REFERENCES agent_runs(id),
  status         TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                   'queued', 'running', 'waiting_approval', 'waiting_children', 'succeeded',
                   'failed', 'timed_out', 'cancelled')),
  provider       TEXT,
  model          TEXT,
  tier           TEXT,
  prompt_hash    TEXT,
  policy_version INTEGER,
  steps          INTEGER NOT NULL DEFAULT 0,
  tool_calls     INTEGER NOT NULL DEFAULT 0,
  input_tokens   BIGINT NOT NULL DEFAULT 0,
  cached_tokens  BIGINT NOT NULL DEFAULT 0,
  output_tokens  BIGINT NOT NULL DEFAULT 0,
  cost_usd       NUMERIC(14, 6) NOT NULL DEFAULT 0,
  -- The conversation as sent (already redacted), kept only while the run can still resume.
  checkpoint     JSONB,
  output         JSONB,
  error_code     TEXT,
  error_detail   TEXT,
  lease_owner    TEXT,
  lease_until    TIMESTAMPTZ,
  deadline_at    TIMESTAMPTZ,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  started_at     TIMESTAMPTZ,
  finished_at    TIMESTAMPTZ,
  UNIQUE (task_id, attempt)
);
-- One live attempt per task, whatever two workers believe.
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_run_live ON agent_runs (task_id)
  WHERE status IN ('queued', 'running', 'waiting_approval', 'waiting_children');
CREATE INDEX IF NOT EXISTS idx_agent_runs_recent ON agent_runs (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_lease ON agent_runs (lease_until) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS agent_run_steps (
  id         BIGSERIAL PRIMARY KEY,
  run_id     BIGINT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
  seq        INTEGER NOT NULL,
  kind       TEXT NOT NULL CHECK (kind IN ('plan', 'model', 'tool', 'verify', 'approval', 'children',
                                           'note', 'error')),
  summary    TEXT NOT NULL DEFAULT '',
  detail     JSONB NOT NULL DEFAULT '{}'::jsonb,
  latency_ms INTEGER,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (run_id, seq)
);

CREATE TABLE IF NOT EXISTS agent_approvals (
  id              BIGSERIAL PRIMARY KEY,
  org_id          BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id         BIGINT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  instance_id     BIGINT NOT NULL REFERENCES agent_instances(id) ON DELETE CASCADE,
  run_id          BIGINT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
  requested_by_agent TEXT NOT NULL,
  tool_key        TEXT NOT NULL,
  tool_version    INTEGER NOT NULL,
  resource        TEXT NOT NULL DEFAULT '',
  args            JSONB NOT NULL,                -- the exact validated arguments, and only these
  payload_hash    TEXT NOT NULL,
  summary         TEXT NOT NULL,
  risk            TEXT NOT NULL CHECK (risk IN ('low', 'medium', 'high', 'critical')),
  reason          TEXT NOT NULL DEFAULT '',
  evidence        JSONB NOT NULL DEFAULT '[]'::jsonb,
  impact          TEXT NOT NULL DEFAULT '',
  min_role        TEXT NOT NULL DEFAULT 'admin' CHECK (min_role IN ('manager', 'admin', 'owner')),
  status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                    'pending', 'approved', 'rejected', 'expired', 'cancelled', 'executed',
                    'invalidated')),
  idempotency_key TEXT NOT NULL UNIQUE,
  policy_version  INTEGER NOT NULL,
  requested_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at      TIMESTAMPTZ NOT NULL,
  decided_by      BIGINT REFERENCES users(id),
  decided_at      TIMESTAMPTZ,
  comment         TEXT NOT NULL DEFAULT '',
  executed_at     TIMESTAMPTZ,
  -- An approval is a recorded act by a signed-in person. A row cannot say otherwise.
  CHECK (status NOT IN ('approved', 'rejected', 'executed')
         OR (decided_by IS NOT NULL AND decided_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_agent_approvals_inbox ON agent_approvals (org_id, status, expires_at);

CREATE TABLE IF NOT EXISTS agent_tool_calls (
  id              BIGSERIAL PRIMARY KEY,
  org_id          BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  run_id          BIGINT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
  task_id         BIGINT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  agent_key       TEXT NOT NULL,
  call_ref        TEXT NOT NULL,               -- the provider's tool-call id, unique in a run
  tool_key        TEXT NOT NULL,
  tool_version    INTEGER,
  mutates         BOOLEAN NOT NULL DEFAULT false,
  args            JSONB NOT NULL DEFAULT '{}'::jsonb,   -- redacted
  args_hash       TEXT NOT NULL,
  status          TEXT NOT NULL CHECK (status IN ('started', 'ok', 'error', 'denied', 'invalid',
                                                  'awaiting_approval', 'unknown')),
  error_code      TEXT,
  error_detail    TEXT,
  result          JSONB,                                -- redacted and size-bounded
  idempotency_key TEXT,
  approval_id     BIGINT REFERENCES agent_approvals(id),
  latency_ms      INTEGER,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at     TIMESTAMPTZ,
  UNIQUE (run_id, call_ref)
);
-- A mutating action with the same key runs once, across attempts and processes.
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_tool_effect ON agent_tool_calls (idempotency_key)
  WHERE idempotency_key IS NOT NULL AND status IN ('started', 'ok', 'unknown');
CREATE INDEX IF NOT EXISTS idx_agent_tool_calls_tool ON agent_tool_calls (org_id, tool_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_tool_calls_task ON agent_tool_calls (task_id, id);

CREATE TABLE IF NOT EXISTS agent_memory_items (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  namespace      TEXT NOT NULL,
  title          TEXT NOT NULL,
  body           TEXT NOT NULL,
  fact_type      TEXT NOT NULL CHECK (fact_type IN (
                   'verified_fact', 'human_policy', 'historical_observation', 'model_summary',
                   'hypothesis', 'external_claim')),
  status         TEXT NOT NULL DEFAULT 'proposed'
                 CHECK (status IN ('proposed', 'active', 'rejected', 'superseded')),
  classification TEXT NOT NULL DEFAULT 'internal' CHECK (classification IN (
                   'public', 'internal', 'confidential', 'customer_sensitive', 'financial',
                   'regulated')),
  source_kind    TEXT NOT NULL,
  source_ref     TEXT NOT NULL DEFAULT '',
  source_at      TIMESTAMPTZ,
  version        INTEGER NOT NULL DEFAULT 1,
  supersedes_id  BIGINT REFERENCES agent_memory_items(id),
  proposed_by_agent TEXT,
  task_id        BIGINT REFERENCES agent_tasks(task_id) ON DELETE SET NULL,
  reviewed_by    BIGINT REFERENCES users(id),
  reviewed_at    TIMESTAMPTZ,
  expires_at     TIMESTAMPTZ,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  search         TSVECTOR GENERATED ALWAYS AS (
                   setweight(to_tsvector('english', title), 'A')
                   || setweight(to_tsvector('english', body), 'B')) STORED,
  -- Nothing becomes a verified fact or a policy without a named reviewer.
  CHECK (NOT (status = 'active' AND fact_type IN ('verified_fact', 'human_policy'))
         OR reviewed_by IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_agent_memory_search ON agent_memory_items USING GIN (search);
CREATE INDEX IF NOT EXISTS idx_agent_memory_ns ON agent_memory_items (org_id, namespace, status);

-- Documents agents produce: reports, legal drafts, postmortems, specifications, job descriptions.
CREATE TABLE IF NOT EXISTS agent_artifacts (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id        BIGINT REFERENCES agent_tasks(task_id) ON DELETE SET NULL,
  run_id         BIGINT REFERENCES agent_runs(id) ON DELETE SET NULL,
  agent_key      TEXT NOT NULL,
  kind           TEXT NOT NULL,
  title          TEXT NOT NULL,
  body           TEXT NOT NULL,
  data           JSONB NOT NULL DEFAULT '{}'::jsonb,
  classification TEXT NOT NULL DEFAULT 'internal',
  review         TEXT NOT NULL DEFAULT 'not_required'
                 CHECK (review IN ('not_required', 'needs_human_review', 'approved', 'rejected')),
  reviewed_by    BIGINT REFERENCES users(id),
  reviewed_at    TIMESTAMPTZ,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (review NOT IN ('approved', 'rejected') OR reviewed_by IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_agent_artifacts_kind ON agent_artifacts (org_id, kind, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_evaluations (
  id              BIGSERIAL PRIMARY KEY,
  org_id          BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  run_id          BIGINT REFERENCES agent_runs(id) ON DELETE CASCADE,
  task_id         BIGINT REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  agent_key       TEXT NOT NULL,
  evaluator       TEXT NOT NULL,      -- 'deterministic', an agent_key, 'human' or 'suite:<name>'
  verdict         TEXT NOT NULL CHECK (verdict IN ('pass', 'fail', 'inconclusive')),
  score           NUMERIC(5, 2),
  checks          JSONB NOT NULL DEFAULT '[]'::jsonb,
  note            TEXT NOT NULL DEFAULT '',
  created_by      BIGINT REFERENCES users(id),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (evaluator <> agent_key)      -- nobody signs off their own work
);
CREATE INDEX IF NOT EXISTS idx_agent_evaluations_agent ON agent_evaluations (org_id, agent_key, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_provider_usage (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  run_id         BIGINT REFERENCES agent_runs(id) ON DELETE SET NULL,
  task_id        BIGINT REFERENCES agent_tasks(task_id) ON DELETE SET NULL,
  agent_key      TEXT NOT NULL,
  department     TEXT NOT NULL,
  purpose        TEXT NOT NULL,
  provider       TEXT NOT NULL,
  model          TEXT NOT NULL,
  tier           TEXT NOT NULL,
  request_id     TEXT,
  ok             BOOLEAN NOT NULL,
  error_code     TEXT,
  input_tokens   BIGINT NOT NULL DEFAULT 0,
  cached_tokens  BIGINT NOT NULL DEFAULT 0,
  cache_write_tokens BIGINT NOT NULL DEFAULT 0,
  output_tokens  BIGINT NOT NULL DEFAULT 0,
  latency_ms     INTEGER,
  cost_usd       NUMERIC(14, 6),                 -- NULL: no published rate known for the model
  cost_basis     TEXT NOT NULL CHECK (cost_basis IN ('provider_reported', 'estimated', 'unknown',
                                                     'mock')),
  data_class     TEXT NOT NULL,
  redaction_version TEXT NOT NULL,
  redactions     INTEGER NOT NULL DEFAULT 0,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_usage_time ON agent_provider_usage (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_usage_agent ON agent_provider_usage (org_id, agent_key, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_provider_health (
  provider      TEXT PRIMARY KEY,
  failures      INTEGER NOT NULL DEFAULT 0,
  opened_until  TIMESTAMPTZ,
  last_ok_at    TIMESTAMPTZ,
  last_error_at TIMESTAMPTZ,
  last_error    TEXT
);

-- Audit trail and outbox in one: written in the same transaction as the change it describes.
-- `handled_at` is set by the consumer that reacts to it (parent roll-up, notifications).
CREATE TABLE IF NOT EXISTS agent_events (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  task_id    BIGINT REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
  run_id     BIGINT REFERENCES agent_runs(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,
  from_state TEXT,
  to_state   TEXT,
  actor_kind TEXT NOT NULL CHECK (actor_kind IN ('system', 'agent', 'user')),
  actor      TEXT NOT NULL DEFAULT '',
  detail     JSONB NOT NULL DEFAULT '{}'::jsonb,
  needs_handling BOOLEAN NOT NULL DEFAULT false,
  handled_at TIMESTAMPTZ,
  attempts   INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_events_task ON agent_events (task_id, id);
CREATE INDEX IF NOT EXISTS idx_agent_events_outbox ON agent_events (id)
  WHERE needs_handling AND handled_at IS NULL;

-- Position in the SaaS signed event feed, and the last reason a pull failed.
CREATE TABLE IF NOT EXISTS agent_feed_cursors (
  name       TEXT PRIMARY KEY,
  cursor     TEXT NOT NULL DEFAULT '',
  last_ok_at TIMESTAMPTZ,
  last_error TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO agent_policy_versions (org_id, version, policy, note)
VALUES (1, 1, '{"source": "growth_api/app/agents/policy_engine.py", "baseline": 1}'::jsonb,
        'Shipped policy')
ON CONFLICT (org_id, version) DO NOTHING;
