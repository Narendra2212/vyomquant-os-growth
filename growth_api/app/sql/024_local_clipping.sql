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
-- WHAT ACTUALLY NEEDS CHANGING: one value in one CHECK.
--
-- `media_assets.provider` is a closed vocabulary, and a clip cut on our own hardware is not any
-- of the eight values it already allows. It is specifically not 'vizard' -- that would claim a
-- paid provider produced it and make the library's provenance filter lie about what was bought
-- -- and not 'render', which means output of the video pipeline's render stage.
--
-- Dropped and re-added rather than guarded, because PostgreSQL has no
-- `ADD CONSTRAINT IF NOT EXISTS`. 019 establishes this idiom for the same constraint and 020
-- follows it for the usage ledger; the drop is `IF EXISTS`, so the pair is idempotent.
--
-- NOTHING IS ADDED TO `creative_provider_usage.provider`. Local clipping spends worker CPU and
-- no provider money, and 'ffmpeg' is already in that vocabulary for exactly this kind of cost.
-- A new ledger value would imply a new bill.

ALTER TABLE media_assets DROP CONSTRAINT IF EXISTS media_assets_provider_check;
ALTER TABLE media_assets ADD CONSTRAINT media_assets_provider_check
  CHECK (provider IS NULL OR provider IN
         ('upload', 'obs', 'veo', 'vizard', 'adobe_express', 'pexels', 'render', 'tts',
          'localclip'));

-- Finding a provider's projects is now a real query rather than a scan: with two providers in
-- one table, the listing and the sweeps both filter on it.
CREATE INDEX IF NOT EXISTS idx_vizard_projects_provider
  ON vizard_projects (org_id, provider, created_at DESC);

COMMENT ON COLUMN vizard_projects.provider IS
  'Which clipping provider produced this project: ''vizard'' for the paid API, ''localclip'' '
  'for transcribe-and-cut on our own worker. No CHECK, so a third provider needs no migration.';
