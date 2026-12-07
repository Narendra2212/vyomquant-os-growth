-- v33: autopilot formats. A plan now produces text posts, image carousels or narrated videos.
--
-- Additive and idempotent: every statement is a no-op the second time migrate.run() executes it.
--
-- `format` decides what one firing makes:
--   text      one written post per destination (the v32 behaviour, and the default)
--   carousel  slide copy rendered to branded images, attached in order to one item
--   video     a video_projects pipeline run (script, voiceover, b-roll, render, SEO); when it
--             finishes, the long cut is filed for YouTube and the vertical short for Shorts,
--             Reels, Threads, X, Telegram, Discord and the rest
--
-- A video or carousel firing is asynchronous: the run is recorded as `rendering` with the work
-- it is waiting on, and the autopilot sweep files the item once that work is done.
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS format TEXT NOT NULL DEFAULT 'text';
ALTER TABLE autopilot_plans DROP CONSTRAINT IF EXISTS autopilot_plans_format_check;
ALTER TABLE autopilot_plans ADD CONSTRAINT autopilot_plans_format_check
  CHECK (format IN ('text', 'carousel', 'video'));

ALTER TABLE autopilot_runs ADD COLUMN IF NOT EXISTS video_project_id BIGINT
  REFERENCES video_projects(id) ON DELETE SET NULL;
ALTER TABLE autopilot_runs ADD COLUMN IF NOT EXISTS short_item_id BIGINT
  REFERENCES social_content_items(id) ON DELETE SET NULL;
ALTER TABLE autopilot_runs DROP CONSTRAINT IF EXISTS autopilot_runs_status_check;
ALTER TABLE autopilot_runs ADD CONSTRAINT autopilot_runs_status_check
  CHECK (status IN ('drafted', 'approved', 'scheduled', 'skipped', 'failed', 'rendering'));
CREATE INDEX IF NOT EXISTS autopilot_runs_rendering_idx
  ON autopilot_runs (id) WHERE status = 'rendering';
