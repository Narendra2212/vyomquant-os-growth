-- v24: local clip extraction as a second clipping provider.
--
-- Additive and idempotent. No new table, and that is the point of the file being this short:
-- `vizard_projects.provider` was declared as `TEXT NOT NULL DEFAULT 'vizard'` with no CHECK
-- precisely so a second clipping provider would need no schema of its own, and `vizard_clips`
-- already hangs off that row. A local run is the same row shape, the same statuses and the same
-- clip table, so every surface that lists clipping projects lists these too without being told.
--
-- (020 and 022 are this author's; 021 and 023 are concurrent work on the same tree. Numbers are
-- unique, which `test_creative_pipeline` asserts.)
--
-- WHERE THE NEW PROVENANCE VALUE LIVES, AND WHY IT IS NOT IN THIS FILE.
--
-- A local clip needs `media_assets.provider = 'localclip'`. It is specifically not 'vizard' --
-- that would claim a paid provider produced it and make the library's provenance filter lie
-- about what was bought -- and not 'render', which means output of the video pipeline's render
-- stage.
--
-- That value is declared in `019_creative_production.sql`, not here, and the reason is worth
-- stating because the obvious approach does not work. `migrate.run()` replays every file on
-- every startup, and 019 drops and re-adds `media_assets_provider_check` with its own list.
-- Widening the constraint in this file would therefore be undone on the next boot -- and 019's
-- `ADD CONSTRAINT` would then *fail*, because it validates existing rows and a clip stored as
-- 'localclip' violates the narrower list. Every migration after that point would stop running
-- on a deployment that worked the day before.
--
-- The first version of this file did exactly that, and the suite caught it on the second run
-- against the same database with "check constraint is violated by some row".
--
-- The rule that falls out of it: a CHECK that an early migration re-creates has exactly one
-- definition, in that early migration, whatever feature needs the value.
--
-- NOTHING IS ADDED TO `creative_provider_usage.provider`. Local clipping spends worker CPU and
-- no provider money, and 'ffmpeg' is already in that vocabulary for exactly this kind of cost.
-- A new ledger value would imply a new bill.

-- `creative_sessions.source_type` is also a closed vocabulary, and local clipping is none of
-- its six values. The near misses were both wrong in a way that would have mattered later:
-- 'vizard_clipping' names a paid provider that was not used, and 'ffmpeg_composition' means
-- assembling a cut from several clips, which is the composer's job and not this one. So the
-- vocabulary gains the value it is missing rather than borrowing the nearest wrong one.
ALTER TABLE creative_sessions DROP CONSTRAINT IF EXISTS creative_sessions_source_type_check;
ALTER TABLE creative_sessions ADD CONSTRAINT creative_sessions_source_type_check
  CHECK (source_type IN ('obs_recording', 'veo_generation', 'vizard_clipping',
                         'adobe_design', 'ffmpeg_composition', 'upload', 'local_clipping'));

-- Finding a provider's projects is now a real query rather than a scan: with two providers in
-- one table, the listing and the sweeps both filter on it.
CREATE INDEX IF NOT EXISTS idx_vizard_projects_provider
  ON vizard_projects (org_id, provider, created_at DESC);

COMMENT ON COLUMN vizard_projects.provider IS
  'Which clipping provider produced this project: ''vizard'' for the paid API, ''localclip'' '
  'for transcribe-and-cut on our own worker. No CHECK, so a third provider needs no migration.';
