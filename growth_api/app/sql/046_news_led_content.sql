-- ---------------------------------------------------------------------------------------------
-- 046 — News-led content: carousels that exist without a destination, video segments, manifests.
--
-- Additive and idempotent. Three things the news-to-content engine needs that 044/045 lack:
--
-- 1. A carousel is a real output even when no social account is connected. Its artefact is the
--    set of rendered slide images, recorded on the output as a manifest (asset ids, order, size,
--    checksum, per-image verification, the brand check and the renderer). `generated_asset_type`
--    gains 'carousel' for it.
--
-- 2. An output that a reviewer turns down needs a state of its own: 'rejected'. Before this a
--    destination-less output had no way to say "looked at, not wanted" short of being cancelled.
--
-- 3. Video scenes carry the narrative segment they belong to -- hook, news, transition,
--    vyomquant_ad, cta, disclaimer -- so the order "news first, advertisement after" can be
--    checked on the scenes that are actually rendered, and the advertisement scene cannot be
--    deleted or edited away while the project requires it.
-- ---------------------------------------------------------------------------------------------

ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS asset_manifest JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE content_run_outputs
  DROP CONSTRAINT IF EXISTS content_run_outputs_generated_asset_type_check;
ALTER TABLE content_run_outputs
  ADD CONSTRAINT content_run_outputs_generated_asset_type_check
  CHECK (generated_asset_type IS NULL OR generated_asset_type IN
         ('draft', 'content_item', 'video_project', 'autopilot_plan', 'carousel'));

ALTER TABLE content_run_outputs DROP CONSTRAINT IF EXISTS content_run_outputs_status_check;
ALTER TABLE content_run_outputs
  ADD CONSTRAINT content_run_outputs_status_check
  CHECK (status IN ('pending', 'generating', 'generated', 'compliance_blocked', 'brand_blocked',
                    'needs_review', 'approved', 'rejected', 'published', 'failed',
                    'cancelled'));

ALTER TABLE video_scenes
  ADD COLUMN IF NOT EXISTS segment TEXT NOT NULL DEFAULT '';
