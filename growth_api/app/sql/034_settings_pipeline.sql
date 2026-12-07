-- 034: platform settings managed from the UI, media-worker heartbeats, one-off autopilot runs.
--
-- app_settings holds configuration an owner enters on /admin/pipeline/setup instead of in the
-- server environment. Only names in settings.CATALOGUE are ever read back. Secret values are
-- stored as `v1:` Fernet ciphertext through crypto.py, never in plaintext; non-secret values
-- (switches, ids, handles) are stored as typed.
CREATE TABLE IF NOT EXISTS app_settings (
  name        TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  secret      BOOLEAN NOT NULL DEFAULT false,
  updated_by  BIGINT REFERENCES users(id) ON DELETE SET NULL,
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per media worker process, refreshed every minute. This is how the web host knows a
-- worker exists, what it can do (FFmpeg, voice, fonts, Veo), and whether it is still alive.
CREATE TABLE IF NOT EXISTS worker_heartbeats (
  worker_id    TEXT PRIMARY KEY,
  kinds        TEXT NOT NULL DEFAULT '',
  capabilities JSONB NOT NULL DEFAULT '{}'::jsonb,
  started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  seen_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A one-off plan backs a "generate now" request from the pipeline page. It runs once and
-- disables itself, and the plan list hides it.
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS one_off BOOLEAN NOT NULL DEFAULT false;
