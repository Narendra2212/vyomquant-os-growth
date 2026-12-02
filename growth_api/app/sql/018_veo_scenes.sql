-- v18: Google Veo scene packs and generated scenes.
--
-- Additive and idempotent, as every file here must be: migrate.py executes all of them on every
-- startup, so each statement is a no-op the second time. Nothing in this file alters a table an
-- earlier migration created; the two foreign keys point *into* 014's tables and 012's
-- organisations, and neither is modified.
--
-- WHAT THIS ADDS, AND WHY IT IS NOT video_projects.
--
-- `014_media_video.sql` already models a generative pipeline: one project, seven stages, a
-- JSONB artefact bag, one landscape render and a vertical cut. That shape fits a narrated
-- explainer built from stock b-roll, which is what it was written for. It does not fit a
-- storyboarded advertisement, because the unit of failure is different.
--
-- A Veo campaign is N independently billed provider operations. Scene 4 can be refused by the
-- model's safety filter while scenes 1, 2, 3 and 5 are already paid for and stored. The
-- operator then wants to re-prompt scene 4 alone. Expressed in `artefacts` that is a JSONB
-- array whose element status has to be read, mutated and written back by every worker tick,
-- with no row to lock and no constraint to stop two ticks submitting scene 4 twice -- and a
-- duplicate submission here is a duplicate charge, not a duplicate log line.
--
-- So a scene is a row. `veo_scenes.status` is the state a worker claims with a conditional
-- UPDATE, `provider_operation_id` is the resumption token that makes polling survive a worker
-- crash, and `uq_veo_scenes_slot` is the constraint that makes "scene 4 of pack 9" a thing
-- there can only be one of.
--
-- The pack still *belongs* to a video_project when the operator started from one, so the
-- existing pipeline keeps ownership of narration, voiceover, subtitles, branding and the final
-- composition. This file adds the footage; it does not add a second renderer or a second
-- media library.
--
-- COST COLUMNS ARE THREE-VALUED ON PURPOSE.
--
-- `estimated_cost_usd` is NULL when no per-second rate is configured, and that is not the same
-- as zero. A zero would render as "this campaign is free", which is the one thing an operator
-- must never be told about a billable provider. `actual_cost_usd` stays NULL until a figure
-- arrives from outside this application: the Veo API returns no per-request price, so a value
-- here means someone reconciled an invoice. Nothing in the application writes it from an
-- estimate.

-- ---------------------------------------------------------------------------------------------
-- veo_scene_packs -- one storyboarded campaign
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS veo_scene_packs (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  -- The existing pipeline's project, when the pack was started from one. Nullable because an
  -- operator may generate footage before deciding which campaign it serves. ON DELETE SET NULL
  -- rather than CASCADE: the generated MP4s were paid for and are registered in media_assets,
  -- so deleting a project must not delete the record of what was bought.
  project_id         BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  title              TEXT NOT NULL DEFAULT '',
  topic              TEXT NOT NULL DEFAULT '',
  objective          TEXT NOT NULL DEFAULT '',
  audience           TEXT NOT NULL DEFAULT '',
  visual_style       TEXT NOT NULL DEFAULT '',
  -- Destinations this campaign is aimed at. Stored so the dashboard can show intent; the
  -- actual publish still goes through social_platform_targets in 015, which is the only
  -- table that decides where anything is published.
  platforms          TEXT[] NOT NULL DEFAULT '{}',
  -- Who asked for it. NOT NULL: every billable request is traceable to a person (R5.11), and a
  -- pack with no requester would be a charge nobody authorised.
  requested_by       BIGINT NOT NULL REFERENCES users(id),
  provider           TEXT NOT NULL DEFAULT 'google-veo',
  -- The resolved model id, e.g. veo-3.1-fast-generate-001. Recorded rather than derived from
  -- the tier, because the tier -> model mapping is an environment variable and may be
  -- repointed; what a pack was actually generated with must not change retroactively.
  model              TEXT NOT NULL,
  model_tier         TEXT NOT NULL DEFAULT 'fast' CHECK (model_tier IN ('fast', 'standard')),
  aspect_ratio       TEXT NOT NULL CHECK (aspect_ratio IN ('16:9', '9:16')),
  resolution         TEXT NOT NULL DEFAULT '720p' CHECK (resolution IN ('720p', '1080p')),
  scene_count        INTEGER NOT NULL CHECK (scene_count > 0),
  status             TEXT NOT NULL DEFAULT 'planning'
                     CHECK (status IN ('planning', 'generating', 'ready', 'partial',
                                       'failed', 'cancelled')),
  -- NULL means no per-second rate is configured, not that generation is free. See the header.
  estimated_cost_usd NUMERIC(12, 4),
  -- Written only from a reconciled invoice or a provider-reported figure. Never from an
  -- estimate.
  actual_cost_usd    NUMERIC(12, 4),
  -- Ceiling for this pack. A submission that would push the pack's running estimate past this
  -- is refused before the provider is called, which is the only point at which refusing is
  -- free. NULL means no pack-level ceiling, and the per-request cap still applies.
  budget_usd         NUMERIC(12, 4),
  last_error         TEXT,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  started_at         TIMESTAMPTZ,
  completed_at       TIMESTAMPTZ
);

-- The dashboard listing and the history filter, newest first inside one organisation.
CREATE INDEX IF NOT EXISTS idx_veo_packs_org
  ON veo_scene_packs (org_id, created_at DESC);
-- Packs the worker still has work for. Partial so the index stays small as history grows.
CREATE INDEX IF NOT EXISTS idx_veo_packs_active
  ON veo_scene_packs (org_id, status)
  WHERE status IN ('planning', 'generating');
CREATE INDEX IF NOT EXISTS idx_veo_packs_project
  ON veo_scene_packs (project_id) WHERE project_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- veo_scenes -- one provider operation, one stored clip
-- ---------------------------------------------------------------------------------------------
-- The state machine, and what moves a row between states:
--
--   queued      the pack was created; nothing has been sent and nothing is billable yet
--   submitting  a worker has claimed this row with a conditional UPDATE and is calling Veo
--   processing  the provider accepted it; provider_operation_id is set and polling resumes
--   storing     the operation finished; the MP4 is being fetched into media storage
--   ready       media_asset_id is set and the clip is in the existing media library
--   failed      retries are exhausted, or the provider refused in a way a retry will not fix
--   blocked     a configuration or compliance reason a person has to clear; never retried
--   cancelled   an operator stopped it
--
-- `submitting` exists as its own state rather than being folded into `processing` because it
-- is the window in which money is spent but no operation id is known yet. A worker that dies
-- in that window leaves a row that must NOT be resubmitted blindly: it may already have been
-- charged. Reconciling it is an operator action, which is why `reap_stuck_submissions` moves
-- it to `failed` with a message saying so instead of back to `queued`.
CREATE TABLE IF NOT EXISTS veo_scenes (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  scene_pack_id      BIGINT NOT NULL REFERENCES veo_scene_packs(id) ON DELETE CASCADE,
  project_id         BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  -- Position in the storyboard, 1-based. Ordering for composition comes from here, not from
  -- the insertion order or the id, so a replaced scene keeps its place in the cut.
  scene_index        INTEGER NOT NULL CHECK (scene_index > 0),
  label              TEXT NOT NULL DEFAULT '',
  prompt             TEXT NOT NULL,
  negative_prompt    TEXT NOT NULL DEFAULT '',
  model              TEXT NOT NULL,
  model_tier         TEXT NOT NULL DEFAULT 'fast' CHECK (model_tier IN ('fast', 'standard')),
  -- 4, 6 or 8. Constrained in the database and not only in Python: these are the three values
  -- Veo 3.1 accepts, and a row carrying 5 would be a request the provider rejects after it has
  -- been queued, retried and backed off five times.
  duration_seconds   INTEGER NOT NULL DEFAULT 8 CHECK (duration_seconds IN (4, 6, 8)),
  aspect_ratio       TEXT NOT NULL CHECK (aspect_ratio IN ('16:9', '9:16')),
  resolution         TEXT NOT NULL DEFAULT '720p' CHECK (resolution IN ('720p', '1080p')),
  -- Optional first frame, as an existing media_assets row. A reference image makes this an
  -- image-to-video request, which Veo 3.1 only supports at 8 seconds -- enforced in veo.py,
  -- where the message can explain it.
  reference_asset_id BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  -- The provider's full long-running operation name. The resumption token: a worker holds no
  -- state between ticks, so this column is what lets polling continue after a crash, a deploy
  -- or a lease expiry.
  provider_operation_id TEXT,
  status             TEXT NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'submitting', 'processing', 'storing',
                                       'ready', 'failed', 'blocked', 'cancelled')),
  -- The clip, once it is in the existing media library. This is the join that keeps one source
  -- of truth: a generated scene is a media_assets row like any other, and the Veo tables add a
  -- pointer rather than a parallel library.
  media_asset_id     BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  storage_key        TEXT,
  duration_actual_s  NUMERIC(10, 3),
  width              INTEGER,
  height             INTEGER,
  estimated_cost_usd NUMERIC(12, 4),
  actual_cost_usd    NUMERIC(12, 4),
  retry_count        INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
  -- How many times this scene has been polled. Part of the poll job's idempotency key, so a
  -- repeated worker tick re-derives the same key and enqueues nothing.
  poll_count         INTEGER NOT NULL DEFAULT 0 CHECK (poll_count >= 0),
  last_error         TEXT,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  submitted_at       TIMESTAMPTZ,
  completed_at       TIMESTAMPTZ
);

-- One scene per slot per pack. The duplicate-generation guard: re-running the planner, a double
-- click or two concurrent ticks cannot produce a second scene 4, and a second scene 4 is a
-- second charge.
CREATE UNIQUE INDEX IF NOT EXISTS uq_veo_scenes_slot
  ON veo_scenes (scene_pack_id, scene_index);
-- Composition reads a pack in storyboard order.
CREATE INDEX IF NOT EXISTS idx_veo_scenes_pack
  ON veo_scenes (scene_pack_id, scene_index);
-- The worker's queue: what still needs submitting, polling or storing.
CREATE INDEX IF NOT EXISTS idx_veo_scenes_pending
  ON veo_scenes (org_id, status, created_at)
  WHERE status IN ('queued', 'submitting', 'processing', 'storing');
-- Operation lookup, for reconciling a provider operation back to its scene.
CREATE INDEX IF NOT EXISTS idx_veo_scenes_operation
  ON veo_scenes (provider_operation_id)
  WHERE provider_operation_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_veo_scenes_asset
  ON veo_scenes (media_asset_id) WHERE media_asset_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- veo_usage_events -- the append-only spend and outcome trail
-- ---------------------------------------------------------------------------------------------
-- Separate from veo_scenes because a scene row is mutable state and this is history. A scene
-- retried four times has one row there and five rows here, and the question "what did this
-- campaign cost, including the attempts that produced nothing" is only answerable from the
-- history. `014`'s video_project_events exists for the same reason and is not reused: its
-- columns are model tokens, and these are video-seconds.
CREATE TABLE IF NOT EXISTS veo_usage_events (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  scene_pack_id      BIGINT REFERENCES veo_scene_packs(id) ON DELETE CASCADE,
  scene_id           BIGINT REFERENCES veo_scenes(id) ON DELETE SET NULL,
  -- Who the charge is attributable to. Nullable only because a worker-side event (a poll, a
  -- store) has no interactive user; the submission that spent the money always has one.
  actor_id           BIGINT REFERENCES users(id),
  event              TEXT NOT NULL
                     CHECK (event IN ('submitted', 'completed', 'failed', 'cancelled',
                                      'blocked', 'retried', 'stored')),
  model              TEXT NOT NULL DEFAULT '',
  billed_seconds     INTEGER,
  -- What the application believed it would cost at the moment of the event. NULL when no rate
  -- was configured. Never back-filled from a later rate change: the estimate is a record of a
  -- decision, so rewriting it would erase why the decision looked acceptable.
  estimated_cost_usd NUMERIC(12, 4),
  detail             TEXT NOT NULL DEFAULT '',
  at                 TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_veo_usage_pack ON veo_usage_events (scene_pack_id, at);
CREATE INDEX IF NOT EXISTS idx_veo_usage_org ON veo_usage_events (org_id, at DESC);
CREATE INDEX IF NOT EXISTS idx_veo_usage_spend
  ON veo_usage_events (org_id, event, at DESC);
