-- v32: content autopilot. A plan says "draft something on these destinations on this cadence".
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup.
--
-- WHAT A PLAN IS, AND WHAT IT IS NOT.
--
-- A plan is a standing instruction to *generate*, never to publish. Each firing asks the model for
-- one piece of content per destination, files it as an ordinary `social_content_items` row through
-- `publishing.create_item`, and stops. From there the existing gate applies unchanged: compliance,
-- per-platform limits, destination permission, second-reviewer policy, approval, scheduling.
--
-- `auto_approve` is the one switch that lets a plan carry on past that point, and it is narrow on
-- purpose: it only takes effect when the plan was created by the organisation *owner*, it goes
-- through `publishing.approve` like any reviewer's approval (so a blocking compliance finding still
-- refuses it), and the approval row names the plan so the audit trail shows who pre-authorised it.
CREATE TABLE IF NOT EXISTS autopilot_plans (
  id               BIGSERIAL PRIMARY KEY,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  name             TEXT NOT NULL,
  enabled          BOOLEAN NOT NULL DEFAULT false,
  -- Destinations a firing drafts for. A plain array, not a join table: membership is read as a
  -- whole and re-resolved against social_destinations (org-scoped, status-checked) at every run,
  -- so a stale id is skipped with a reason rather than followed.
  destination_ids  BIGINT[] NOT NULL DEFAULT '{}',
  -- Topic pool, rotated in order. Empty means the model proposes a topic, told what was covered
  -- recently so it does not repeat itself.
  topics           TEXT[] NOT NULL DEFAULT '{}',
  angles           TEXT[] NOT NULL DEFAULT '{educational,feature,myth,founder,howto}',
  posts_per_week   INTEGER NOT NULL DEFAULT 3 CHECK (posts_per_week BETWEEN 1 AND 21),
  -- Hour of day, UTC, at which an auto-approved item is scheduled to go out.
  post_hour_utc    INTEGER NOT NULL DEFAULT 4 CHECK (post_hour_utc BETWEEN 0 AND 23),
  auto_approve     BOOLEAN NOT NULL DEFAULT false,
  created_by       BIGINT REFERENCES users(id) ON DELETE SET NULL,
  next_due_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_run_at      TIMESTAMPTZ,
  run_count        INTEGER NOT NULL DEFAULT 0,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS autopilot_plans_due_idx
  ON autopilot_plans (next_due_at) WHERE enabled;

-- One row per firing, including the ones that produced nothing: "why was nothing drafted on
-- Tuesday" has to be answerable from here.
CREATE TABLE IF NOT EXISTS autopilot_runs (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  plan_id     BIGINT NOT NULL REFERENCES autopilot_plans(id) ON DELETE CASCADE,
  item_id     BIGINT REFERENCES social_content_items(id) ON DELETE SET NULL,
  topic       TEXT NOT NULL DEFAULT '',
  angle       TEXT NOT NULL DEFAULT '',
  status      TEXT NOT NULL CHECK (status IN ('drafted', 'approved', 'scheduled', 'skipped',
                                              'failed')),
  detail      TEXT NOT NULL DEFAULT '',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS autopilot_runs_plan_idx ON autopilot_runs (plan_id, created_at DESC);
