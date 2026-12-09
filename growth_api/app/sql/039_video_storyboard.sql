-- 039: scene-by-scene storyboard video engine (Phase A).
--
-- A video is a list of scenes. Each scene carries its own slice of the approved narration, a
-- motion-graphics template with its props, and the outputs made from it (voice, rendered clip),
-- each keyed by a hash of its inputs. Editing one scene therefore re-voices and re-renders that
-- scene only; every other scene is reused from `media_cache`.

-- The new stage, between compliance and voiceover.
DO $$
BEGIN
  IF NOT EXISTS (
      SELECT 1 FROM pg_constraint
       WHERE conrelid = 'video_projects'::regclass AND contype = 'c'
         AND pg_get_constraintdef(oid) LIKE '%storyboard%') THEN
    ALTER TABLE video_projects DROP CONSTRAINT IF EXISTS video_projects_stage_check;
    ALTER TABLE video_projects ADD CONSTRAINT video_projects_stage_check
      CHECK (stage IN ('research', 'script', 'compliance', 'storyboard', 'voiceover', 'broll',
                       'render', 'seo', 'review', 'done'));
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS video_scenes (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL,
  project_id  BIGINT NOT NULL REFERENCES video_projects(id) ON DELETE CASCADE,
  position    INTEGER NOT NULL,
  version     INTEGER NOT NULL DEFAULT 1,
  narration   TEXT NOT NULL DEFAULT '',
  -- 'motion' (HyperFrames template), 'screen' (capture of a product page), 'stock' (Pexels).
  visual      TEXT NOT NULL DEFAULT 'motion' CHECK (visual IN ('motion', 'screen', 'stock')),
  template    TEXT NOT NULL DEFAULT 'title',
  props       JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- {key, hash, duration_s, words:[{w,s,e}], provider}
  audio       JSONB,
  -- {key, hash, seconds, size}
  clip        JSONB,
  compliance  JSONB,
  status      TEXT NOT NULL DEFAULT 'draft'
              CHECK (status IN ('draft', 'voiced', 'rendered', 'failed')),
  last_error  TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS video_scenes_project_idx ON video_scenes (project_id, position);

-- Every edit keeps the previous version, so a scene can be put back.
CREATE TABLE IF NOT EXISTS video_scene_versions (
  id          BIGSERIAL PRIMARY KEY,
  scene_id    BIGINT NOT NULL REFERENCES video_scenes(id) ON DELETE CASCADE,
  version     INTEGER NOT NULL,
  narration   TEXT NOT NULL,
  visual      TEXT NOT NULL,
  template    TEXT NOT NULL,
  props       JSONB NOT NULL,
  edited_by   INTEGER,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS video_scene_versions_scene_idx ON video_scene_versions (scene_id, version);

-- Content-addressed cache of paid-for or slow outputs: voice per text, rendered scene per
-- template+props+duration, page captures. Same inputs, same hash, no second synthesis/render.
CREATE TABLE IF NOT EXISTS media_cache (
  cache_key    TEXT PRIMARY KEY,
  kind         TEXT NOT NULL,
  storage_key  TEXT NOT NULL,
  meta         JSONB NOT NULL DEFAULT '{}'::jsonb,
  hits         INTEGER NOT NULL DEFAULT 0,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- What each stage cost in model spend, so the video page can show a real total.
ALTER TABLE video_project_events ADD COLUMN IF NOT EXISTS cost_usd NUMERIC(12, 6);

-- Wake workers the moment a job is queued (LISTEN growth_jobs) instead of having them poll the
-- table every few seconds. The poll stays as a slow fallback.
CREATE OR REPLACE FUNCTION growth_jobs_notify() RETURNS trigger AS $$
BEGIN
  PERFORM pg_notify('growth_jobs', NEW.kind);
  RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS growth_jobs_notify_insert ON jobs;
CREATE TRIGGER growth_jobs_notify_insert AFTER INSERT ON jobs
  FOR EACH ROW EXECUTE FUNCTION growth_jobs_notify();

-- Small named state for on-demand services (e.g. when the VoxCPM GPU server was last used, so
-- an idle sweep can stop it).
CREATE TABLE IF NOT EXISTS service_state (
  name        TEXT PRIMARY KEY,
  meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
