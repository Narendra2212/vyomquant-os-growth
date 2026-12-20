-- ---------------------------------------------------------------------------------------------
-- 044 — Content Studio production runs.
--
-- One request to make content, whatever its source and however many outputs it asked for, is one
-- `content_runs` row. Each requested output is a `content_run_outputs` row that carries its own
-- state and its own job, so a five-output request where one output fails keeps the other four and
-- can retry only the failure. Each source the brief was built from is a `content_run_sources` row
-- holding an immutable evidence snapshot.
--
-- Why these tables and not a column on the existing ones: before this, "one click" had no
-- identity at all. `crypto_news/content_bridge.py` reached three different generators
-- (`autopilot.run_once`, `common.save_draft`, `video.create_project`), each writing to a different
-- table with a different return shape, and nothing tied the results together. Progress, partial
-- success, retry and provenance all need somewhere to attach, and that is what a run row is.
--
-- These tables do not duplicate `drafts`, `social_content_items`, `autopilot_runs` or
-- `video_projects`. They point at them. The generated artefact stays in its own table, owned by
-- the module that knows how to render and publish it; a run output records *which* artefact its
-- slot produced.
-- ---------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS content_runs (
  id               BIGSERIAL PRIMARY KEY,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  created_by       BIGINT REFERENCES users(id),
  -- Where the brief came from. 'manual' is a typed topic; 'crypto_news' a story; the rest name
  -- existing internal origins so Content Studio is not a crypto-news-only surface.
  source_type      TEXT NOT NULL DEFAULT 'manual'
                   CHECK (source_type IN ('manual', 'crypto_news', 'evergreen', 'product',
                                          'educational', 'autopilot')),
  -- The id *within* that source type (a crypto_news_stories.id for 'crypto_news'). Null for a
  -- typed topic. Deliberately not a foreign key: the referent differs per source_type, so
  -- ownership is verified in code against the owning table before a run is created.
  source_id        BIGINT,
  topic            TEXT NOT NULL DEFAULT '',
  angle            TEXT NOT NULL DEFAULT 'educational',
  -- The editable editorial brief: audience, main message, tone, length, call to action and any
  -- extra instructions. Edited freely without touching the source's evidence snapshot, which is
  -- what `content_run_sources.evidence_snapshot` preserves.
  editorial_brief  JSONB NOT NULL DEFAULT '{}'::jsonb,
  status           TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'partial', 'completed', 'failed',
                                     'cancelled')),
  -- Set once when the run is created and never changed: the denominator for "3 of 5 done" that
  -- stays correct even if an output row is removed. The two counters below are recomputed from
  -- `content_run_outputs` by the orchestrator rather than incremented, so they cannot drift
  -- permanently out of step with the rows they summarise.
  requested_outputs INTEGER NOT NULL DEFAULT 0 CHECK (requested_outputs >= 0),
  completed_outputs INTEGER NOT NULL DEFAULT 0 CHECK (completed_outputs >= 0),
  failed_outputs    INTEGER NOT NULL DEFAULT 0 CHECK (failed_outputs >= 0),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  completed_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS content_runs_org_idx
  ON content_runs (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS content_runs_source_idx
  ON content_runs (org_id, source_type, source_id)
  WHERE source_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS content_runs_open_idx
  ON content_runs (org_id, status)
  WHERE status IN ('queued', 'running', 'partial');


-- ---------------------------------------------------------------------------------------------
-- One requested output. `format` is what to make, `channel` is who it is written for, and
-- `destination_id` is where it posts when a destination was chosen.
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS content_run_outputs (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  run_id         BIGINT NOT NULL REFERENCES content_runs(id) ON DELETE CASCADE,
  format         TEXT NOT NULL
                 CHECK (format IN ('text', 'article', 'carousel', 'video')),
  -- An llm.PLATFORM_SPECS channel key ('x', 'linkedin', 'telegram', 'blog', …), or '' where the
  -- format has no per-channel copy of its own.
  channel        TEXT NOT NULL DEFAULT '',
  destination_id BIGINT REFERENCES social_destinations(id) ON DELETE SET NULL,
  status         TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'generating', 'generated', 'compliance_blocked',
                                   'needs_review', 'approved', 'published', 'failed',
                                   'cancelled')),
  -- Which table the artefact landed in, and its id there. Polymorphic by necessity: a text output
  -- becomes a `drafts` row, a destination-bound one a `social_content_items` row via autopilot,
  -- a video a `video_projects` row. No foreign key can cover all three, so the orchestrator
  -- resolves the id through the owning table *with* an org_id predicate on every read.
  generated_asset_type TEXT
                 CHECK (generated_asset_type IS NULL OR generated_asset_type IN
                        ('draft', 'content_item', 'video_project', 'autopilot_plan')),
  generated_asset_id   BIGINT,
  -- The queue row that produced (or is producing) this output.
  job_id         BIGINT REFERENCES jobs(id) ON DELETE SET NULL,
  attempts       INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  error_message  TEXT,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- One slot per (run, format, channel, destination). A repeated submit of the same request
  -- therefore cannot create a second identical slot. NULLS NOT DISTINCT so that two outputs with
  -- no destination still collide on their format and channel.
  CONSTRAINT content_run_outputs_slot
    UNIQUE NULLS NOT DISTINCT (run_id, format, channel, destination_id)
);

CREATE INDEX IF NOT EXISTS content_run_outputs_run_idx
  ON content_run_outputs (run_id, id);
CREATE INDEX IF NOT EXISTS content_run_outputs_org_status_idx
  ON content_run_outputs (org_id, status);
-- The reverse lookup the audit found missing: "which run produced this draft / item / project?"
CREATE INDEX IF NOT EXISTS content_run_outputs_asset_idx
  ON content_run_outputs (generated_asset_type, generated_asset_id)
  WHERE generated_asset_id IS NOT NULL;


-- ---------------------------------------------------------------------------------------------
-- The sources a run's brief was built from, with the evidence as it read at that moment.
--
-- `evidence_snapshot` is written once and never updated. A story's scores, verification status
-- and even its headline keep moving after a draft is written; the copy must stay auditable
-- against what it was actually written from, which re-reading the live story cannot give.
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS content_run_sources (
  id                BIGSERIAL PRIMARY KEY,
  org_id            BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  run_id            BIGINT NOT NULL REFERENCES content_runs(id) ON DELETE CASCADE,
  source_type       TEXT NOT NULL DEFAULT 'crypto_news'
                    CHECK (source_type IN ('manual', 'crypto_news', 'evergreen', 'product',
                                           'educational', 'autopilot')),
  source_id         BIGINT,
  source_title      TEXT NOT NULL DEFAULT '',
  source_url        TEXT NOT NULL DEFAULT '',
  publisher         TEXT NOT NULL DEFAULT '',
  evidence_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS content_run_sources_run_idx
  ON content_run_sources (run_id, id);
CREATE INDEX IF NOT EXISTS content_run_sources_origin_idx
  ON content_run_sources (org_id, source_type, source_id)
  WHERE source_id IS NOT NULL;


-- ---------------------------------------------------------------------------------------------
-- Organisation isolation for the draft path.
--
-- `drafts` was created in 001 before the product was multi-tenant and no migration since has
-- added `org_id` (002 touched its kind constraint, 003 added batch_id/scheduled_at, 004 added
-- decided_by). The crypto news bridge writes drafts through `common.save_draft` for every
-- article and every channel without a connected destination, so news content derived from one
-- organisation's story was landing in a globally visible table. Same for the batch it groups
-- under.
--
-- DEFAULT 1 keeps every existing row on the home organisation, which is where they were already
-- being read, so this is additive: no existing query changes meaning.
-- ---------------------------------------------------------------------------------------------
ALTER TABLE drafts
  ADD COLUMN IF NOT EXISTS org_id BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id);
ALTER TABLE content_batches
  ADD COLUMN IF NOT EXISTS org_id BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id);

CREATE INDEX IF NOT EXISTS drafts_org_status_idx ON drafts (org_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS content_batches_org_idx ON content_batches (org_id, created_at DESC);

-- The run an existing artefact belongs to, for the modules that read the artefact tables
-- directly (the Review inbox, the video pages) and need to show its origin without scanning
-- `content_run_outputs`.
ALTER TABLE drafts
  ADD COLUMN IF NOT EXISTS content_run_id BIGINT REFERENCES content_runs(id) ON DELETE SET NULL;
ALTER TABLE video_projects
  ADD COLUMN IF NOT EXISTS content_run_id BIGINT REFERENCES content_runs(id) ON DELETE SET NULL;
ALTER TABLE social_content_items
  ADD COLUMN IF NOT EXISTS content_run_id BIGINT REFERENCES content_runs(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS drafts_run_idx ON drafts (content_run_id)
  WHERE content_run_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- An editorial brief for a one-off plan.
--
-- `autopilot.run_plan` calls `_draft_all(topic, angle, chosen)` with no `context`, so until now
-- the only way to give destination-bound generation any direction was to append it to `topic` --
-- which `run_once` truncates to 300 characters. That is what the crypto news bridge was doing
-- with a whole evidence package, so almost all of it was being discarded before the model saw it.
--
-- Empty by default, and `_draft_all` concatenates `topic + context`, so an existing plan with no
-- direction generates exactly the prompt it generated before.
-- ---------------------------------------------------------------------------------------------
ALTER TABLE autopilot_plans
  ADD COLUMN IF NOT EXISTS direction TEXT NOT NULL DEFAULT '';

-- ---------------------------------------------------------------------------------------------
-- The runs a story produced.
--
-- 043 declared `content_item_ids BIGINT[]`, named for `social_content_items`, but the bridge was
-- appending `autopilot_plans` ids to it and nothing ever read the column. A run id is the thing
-- that actually resolves to every output a story produced, through `content_run_outputs`.
-- `content_item_ids` is left in place (dropping a column is not additive, and no reader exists to
-- break) and is simply no longer written.
-- ---------------------------------------------------------------------------------------------
ALTER TABLE crypto_news_stories
  ADD COLUMN IF NOT EXISTS content_run_ids BIGINT[] NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS video_projects_run_idx ON video_projects (content_run_id)
  WHERE content_run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS social_content_items_run_idx ON social_content_items (content_run_id)
  WHERE content_run_id IS NOT NULL;
