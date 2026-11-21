-- v14: media assets, platform variants, and the video production pipeline.
--
-- Additive and idempotent, as every file here must be: migrate.py executes all of them on every
-- startup, so each statement is a no-op the second time.
--
-- This is the schema behind the "create or upload once, publish everywhere" requirement, and it
-- is deliberately split three ways.
--
--   media_assets    the original, never modified, never re-encoded
--   media_variants  derived renditions, one per (asset, platform, purpose)
--   video_projects  the generative pipeline that *produces* an asset
--
-- The split exists because the original and a rendition fail differently. A rendition can be
-- deleted and rebuilt from the original at any time; the original cannot be rebuilt from
-- anything. Storing them in one table with a nullable parent would make "delete every variant
-- and re-run conversion" a query that can destroy the source.

-- ---------------------------------------------------------------------------------------------
-- media_assets -- the original, and the only row the application treats as irreplaceable
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS media_assets (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  kind         TEXT NOT NULL CHECK (kind IN ('image', 'video', 'audio', 'document', 'subtitle')),
  -- Where it came from. 'upload' is a person; 'generated' is the video pipeline; 'studio' is an
  -- existing content draft that grew an attachment. Recorded because the review requirements
  -- differ: generated media carries claims that have to pass the compliance gate, an uploaded
  -- promotional file carries whoever made it.
  origin       TEXT NOT NULL DEFAULT 'upload'
               CHECK (origin IN ('upload', 'generated', 'studio')),
  filename     TEXT NOT NULL,
  mime         TEXT NOT NULL,
  bytes        BIGINT NOT NULL CHECK (bytes >= 0),
  sha256       TEXT NOT NULL,
  storage_key  TEXT NOT NULL UNIQUE,
  -- Probed with ffprobe after upload, not taken from the uploader. Null until the probe runs,
  -- and null is meaningful: it is how the pipeline knows a newly uploaded video has not been
  -- inspected yet, which is the gate before any variant can be planned.
  width        INTEGER,
  height       INTEGER,
  duration_s   NUMERIC(10, 3),
  video_codec  TEXT,
  audio_codec  TEXT,
  probe        JSONB,
  uploaded_by  BIGINT REFERENCES users(id),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The library listing, newest first, inside one organisation.
CREATE INDEX IF NOT EXISTS idx_media_assets_org ON media_assets (org_id, created_at DESC);
-- Re-upload detection: the same bytes uploaded twice in one organisation. Not unique -- the same
-- file legitimately backs two campaigns -- so this is a lookup, not a constraint.
CREATE INDEX IF NOT EXISTS idx_media_assets_digest ON media_assets (org_id, sha256);
-- Assets still waiting to be probed, which is the conversion planner's work queue.
CREATE INDEX IF NOT EXISTS idx_media_assets_unprobed
  ON media_assets (org_id, created_at) WHERE probe IS NULL;

-- ---------------------------------------------------------------------------------------------
-- media_variants -- the derived renditions
-- ---------------------------------------------------------------------------------------------
-- One row per (asset, platform, purpose). `purpose` separates renditions that coexist for the
-- same platform: a YouTube destination needs a video and a thumbnail, and an Instagram Reel
-- needs a 9:16 video and a cover frame.
--
-- `spec` records the recipe that produced the file -- resolution, bitrate, the FFmpeg arguments.
-- Kept because a rendition is only reproducible if the recipe is: when a platform changes its
-- limits, this column is how an operator finds which variants were built to the old ones.
CREATE TABLE IF NOT EXISTS media_variants (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  asset_id     BIGINT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
  platform     TEXT NOT NULL,
  purpose      TEXT NOT NULL DEFAULT 'primary'
               CHECK (purpose IN ('primary', 'thumbnail', 'cover', 'preview', 'caption',
                                  'audio')),
  status       TEXT NOT NULL DEFAULT 'planned'
               CHECK (status IN ('planned', 'processing', 'ready', 'failed', 'skipped')),
  mime         TEXT,
  bytes        BIGINT CHECK (bytes IS NULL OR bytes >= 0),
  width        INTEGER,
  height       INTEGER,
  duration_s   NUMERIC(10, 3),
  storage_key  TEXT UNIQUE,
  spec         JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- Why this rendition cannot exist, when it cannot. Carries the platform's own rule in words
  -- -- "Reels are capped at 90 seconds and this source is 11 minutes" -- so the reviewer sees a
  -- reason rather than a red cross. 'skipped' plus this column is how a destination that is
  -- genuinely impossible is distinguished from one that failed and should be retried.
  note         TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  completed_at TIMESTAMPTZ
);

-- One rendition per purpose per platform per asset. This is the duplicate-work guard for
-- conversion: re-running the planner cannot produce a second 9:16 render of the same source.
CREATE UNIQUE INDEX IF NOT EXISTS uq_media_variants_target
  ON media_variants (asset_id, platform, purpose);
CREATE INDEX IF NOT EXISTS idx_media_variants_asset ON media_variants (asset_id, platform);
CREATE INDEX IF NOT EXISTS idx_media_variants_pending
  ON media_variants (org_id, created_at) WHERE status IN ('planned', 'processing');

-- ---------------------------------------------------------------------------------------------
-- video_projects -- the generative pipeline
-- ---------------------------------------------------------------------------------------------
-- The pipeline adapted from the RichFounder notebook, with the notebook's single linear script
-- turned into persisted stages.
--
-- Why persisted rather than a function call chain. The notebook runs seven stages in one cell
-- with a 60-second sleep before each model call, and a failure at stage six discards stages one
-- to five -- including the model output they paid for. Here each stage writes its result and the
-- next stage is a queued job, so a failure resumes from the last completed stage and no model
-- output is bought twice.
--
-- `stage` is the *next* stage to run, not the last one completed. That makes the resume rule a
-- read of one column rather than a derivation, and makes "what is this project waiting for"
-- answerable without joining the job table.
CREATE TABLE IF NOT EXISTS video_projects (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  title         TEXT NOT NULL DEFAULT '',
  -- What the operator asked for. 'auto' lets the research stage choose within a pillar, which is
  -- the notebook's AUTO mode.
  topic         TEXT NOT NULL DEFAULT '',
  pillar        TEXT NOT NULL DEFAULT 'auto',
  stage         TEXT NOT NULL DEFAULT 'research'
                CHECK (stage IN ('research', 'script', 'compliance', 'voiceover', 'broll',
                                 'render', 'seo', 'review', 'done')),
  status        TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'running', 'blocked', 'awaiting_review', 'ready',
                                  'failed', 'cancelled')),
  -- Per-stage model and pipeline output, keyed by stage name. One JSONB column rather than a
  -- column per stage because the stage list is still moving, and a nullable TEXT column per
  -- stage would mean a migration every time a stage is added or split.
  artefacts     JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- The result of compliance.check() over the narration, stored in full. Not a boolean: the
  -- reviewer needs the rule that fired and the text that fired it, which is what the existing
  -- /approvals and /admin/studio screens already render for a draft.
  compliance    JSONB,
  -- The finished renders. Null until the render stage completes.
  main_asset_id BIGINT REFERENCES media_assets(id),
  -- The vertical cut-downs the notebook calls Short 1 and Short 2. A table would be over-built
  -- for a fixed pair; a second project row would lose the shared research.
  short_asset_ids BIGINT[] NOT NULL DEFAULT '{}',
  last_error    TEXT,
  created_by    BIGINT REFERENCES users(id),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_video_projects_org
  ON video_projects (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_video_projects_active
  ON video_projects (org_id, stage)
  WHERE status IN ('queued', 'running', 'blocked', 'awaiting_review');

-- ---------------------------------------------------------------------------------------------
-- video_project_events -- the pipeline's own timeline
-- ---------------------------------------------------------------------------------------------
-- Append-only. One row per stage attempt, with what it cost and what it produced, so a
-- project's history survives a retry. The model spend matters here in a way it does not
-- elsewhere: the notebook's failure mode was re-running four model calls to recover from one
-- failed render, and this is the record that shows whether that is still happening.
CREATE TABLE IF NOT EXISTS video_project_events (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  project_id  BIGINT NOT NULL REFERENCES video_projects(id) ON DELETE CASCADE,
  stage       TEXT NOT NULL,
  outcome     TEXT NOT NULL CHECK (outcome IN ('started', 'ok', 'failed', 'skipped')),
  detail      TEXT NOT NULL DEFAULT '',
  seconds     NUMERIC(10, 2),
  input_tokens  INTEGER,
  output_tokens INTEGER,
  at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_video_project_events_project
  ON video_project_events (project_id, at);
