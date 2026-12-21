-- ---------------------------------------------------------------------------------------------
-- 045 — Brand-promotion provenance, and the state an output sits in when it has none.
--
-- Mandatory VyomQuant promotion is only real if it is recorded and checked. An output that was
-- generated but whose promotion could not be verified must not reach the Review inbox looking
-- finished, so `brand_blocked` joins the output states, between "generated" and "needs_review".
--
-- The columns record what the brand engine actually used, not what it was asked to use: the
-- policy version, the CTA key and destination, where the promotion was placed, and the
-- validator's verdict with its reasons. That is what makes a published asset auditable back to
-- the exact policy, claim and link that produced it, which matters because advertising claims
-- are the part of this system with legal consequences.
-- ---------------------------------------------------------------------------------------------

-- `content_run_outputs.status` gains 'brand_blocked'. Dropping and re-adding is the only way to
-- widen a CHECK; both statements are idempotent, and no existing row can violate the new list
-- because it is a superset of the old one.
ALTER TABLE content_run_outputs DROP CONSTRAINT IF EXISTS content_run_outputs_status_check;
ALTER TABLE content_run_outputs
  ADD CONSTRAINT content_run_outputs_status_check
  CHECK (status IN ('pending', 'generating', 'generated', 'compliance_blocked', 'brand_blocked',
                    'needs_review', 'approved', 'published', 'failed', 'cancelled'));

-- Per-output brand provenance.
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_required BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_policy_version TEXT NOT NULL DEFAULT '';
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_cta_key TEXT NOT NULL DEFAULT '';
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_cta_url TEXT NOT NULL DEFAULT '';
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_claim TEXT NOT NULL DEFAULT '';
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_placement TEXT NOT NULL DEFAULT '';
-- NULL = never checked; the JSONB carries {ok, missing[], found[], policy_version}.
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_check JSONB;

-- An authorised editor may let an output through without complete promotion. Recorded rather
-- than silent (11.8): who, when and why, so an unbranded published asset is always explainable.
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_override_by BIGINT REFERENCES users(id);
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_override_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE content_run_outputs
  ADD COLUMN IF NOT EXISTS brand_override_at TIMESTAMPTZ;

-- Run-level: whether this run's outputs must be branded, and under which policy.
ALTER TABLE content_runs
  ADD COLUMN IF NOT EXISTS brand_required BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE content_runs
  ADD COLUMN IF NOT EXISTS brand_policy_version TEXT NOT NULL DEFAULT '';

-- Finding the outputs an operator has to deal with.
CREATE INDEX IF NOT EXISTS content_run_outputs_brand_idx
  ON content_run_outputs (org_id, status)
  WHERE status = 'brand_blocked';
CREATE INDEX IF NOT EXISTS content_run_outputs_brand_required_idx
  ON content_run_outputs (run_id)
  WHERE brand_required;

-- ---------------------------------------------------------------------------------------------
-- `crypto_news_stories.content_item_ids` is now unused.
--
-- 043 declared it for `social_content_items` ids; the bridge appended `autopilot_plans` ids to it
-- and nothing ever read it. 044 replaced it with `content_run_ids`, which resolves to every output
-- a story produced. The column was left in place then because dropping one is not additive.
--
-- It is dropped here, deliberately and with the delay: 044 shipped, deployed and has been running,
-- so no process still writes it, and `git grep content_item_ids` finds no reader anywhere in the
-- tree. `IF EXISTS` keeps the file idempotent and makes it a no-op on a database that never had
-- the column.
-- ---------------------------------------------------------------------------------------------
ALTER TABLE crypto_news_stories DROP COLUMN IF EXISTS content_item_ids;
