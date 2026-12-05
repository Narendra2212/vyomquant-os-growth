-- v26: what each published post actually did, including when the platform will not say.
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup, so each statement is a no-op the second time.
--
-- WHY `available` IS A COLUMN AND NOT AN ABSENT ROW.
--
-- Requirement 12.2, and it is the whole design of this table: an unavailable metric must never
-- read as a zero. Three states have to be distinguishable and only one of them is a number:
--
--   available = true,  metrics = {"likes": 0}   the platform says nobody liked it
--   available = false, metrics = {}             the platform will not tell us, and why
--   no row at all                               nobody has looked yet
--
-- A schema that stored only numbers would collapse the first two, and a dashboard reading it
-- would report "0 impressions" for a Telegram channel post whose view count the Bot API simply
-- does not expose. That is a fabricated analytic, which is exactly what the requirement forbids.
--
-- WHY A ROW PER COLLECTION RATHER THAN A ROW PER POST.
--
-- Engagement is a time series: a Reddit post's score moves for days and can go negative, and the
-- useful question is usually "what happened in the first 24 hours". An upserted single row would
-- answer only "what is it now" and would destroy the history needed to notice a post that was
-- removed after being briefly successful.
--
-- The cost is that every reader wants the latest row per target, which is what
-- `idx_social_post_metrics_latest` exists for.

CREATE TABLE IF NOT EXISTS social_post_metrics (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  target_id          BIGINT NOT NULL REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  -- Denormalised from the target so a per-platform query needs no join, and so a disagreement
  -- between the two is detectable rather than assumed impossible.
  platform           TEXT NOT NULL,
  -- False means the platform did not provide these numbers on this attempt. The reason is
  -- required reading for whoever asks why a column is empty, so it is stored rather than
  -- re-derived by a UI that would have to guess.
  available          BOOLEAN NOT NULL,
  unavailable_reason TEXT NOT NULL DEFAULT '',
  -- Metric name -> integer, in each platform's own vocabulary: `likes`, `reposts`,
  -- `impressions`, `score`, `comments`, `reactions`. Deliberately NOT normalised into a shared
  -- set of columns: Reddit's `score` is upvotes minus downvotes and can be negative, X's
  -- `impression_count` is a view count, and a Discord reaction total is neither. Forcing them
  -- into one column named `likes` would make a sum across platforms that means nothing.
  metrics            JSONB NOT NULL DEFAULT '{}'::jsonb,
  collected_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_social_post_metrics_latest
  ON social_post_metrics (target_id, collected_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_post_metrics_org
  ON social_post_metrics (org_id, platform, collected_at DESC);

-- ---------------------------------------------------------------------------------------------
-- social_platform_targets: the tracked link this destination was given
-- ---------------------------------------------------------------------------------------------
-- The UTM-tagged URL built for this destination, stored so attribution can be read back from
-- the post rather than reconstructed by guessing which parameters were used.
--
-- Nullable and empty by default. The link is *not* injected into approved text by any publisher:
-- rewriting a body after approval would publish something the reviewer did not see. It is built
-- for the operator to paste in before approval, and recorded here so the click data that comes
-- back can be joined to the destination that produced it.
ALTER TABLE social_platform_targets
  ADD COLUMN IF NOT EXISTS tracked_url TEXT NOT NULL DEFAULT '';
