-- ---------------------------------------------------------------------------------------------
-- 049 — The feedback loop: how each published post performed, and what the generators learned.
--
-- Additive and idempotent.
--
-- `content_performance` is one row per published target: its score against other posts on the
-- same platform (a percentile, never a cross-platform number), the figures the score came from,
-- and the features of the content (format, hook style, length, hour, ...) that the learner
-- compares. Recomputed from `social_post_metrics`, which stays the raw, append-only record.
--
-- `content_playbooks` is the learner's output: a short list of guidelines per platform, with the
-- evidence behind each and the sample it came from. Versioned rather than overwritten, so a
-- published post can be traced to the playbook that shaped it and the learning can be audited.
-- ---------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS content_performance (
  target_id     BIGINT PRIMARY KEY REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  platform      TEXT NOT NULL,
  item_id       BIGINT,
  content_run_id BIGINT,
  -- 0-100: share of this platform's scored posts (same organisation, recent window) this one
  -- beat. NULL until the post is old enough and its platform reported usable figures.
  percentile    NUMERIC(5,2),
  -- What the percentile ranks: engagement per impression when the platform reports reach,
  -- weighted engagement otherwise. Recorded so a reader knows which.
  basis         TEXT NOT NULL DEFAULT '',
  raw_score     NUMERIC,
  reach         BIGINT,
  engagement    NUMERIC,
  metrics       JSONB NOT NULL DEFAULT '{}'::jsonb,
  features      JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- The playbook versions the content was generated with, so learning can be measured.
  playbooks     JSONB NOT NULL DEFAULT '{}'::jsonb,
  published_at  TIMESTAMPTZ,
  scored_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS content_performance_platform_idx
  ON content_performance (org_id, platform, published_at DESC);

CREATE TABLE IF NOT EXISTS content_playbooks (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  platform     TEXT NOT NULL,
  version      INTEGER NOT NULL,
  -- [{"guideline": "...", "evidence": "..."}], each already checked against the compliance gate
  -- and the brand claim rules.
  guidelines   JSONB NOT NULL DEFAULT '[]'::jsonb,
  -- Feature lifts, the score basis, the posts compared.
  stats        JSONB NOT NULL DEFAULT '{}'::jsonb,
  sample_size  INTEGER NOT NULL DEFAULT 0,
  written_by   TEXT NOT NULL DEFAULT '',
  active       BOOLEAN NOT NULL DEFAULT true,
  -- An operator can switch learning off for a platform; generators then ignore its playbook.
  paused       BOOLEAN NOT NULL DEFAULT false,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (org_id, platform, version)
);

CREATE INDEX IF NOT EXISTS content_playbooks_active_idx
  ON content_playbooks (org_id, platform) WHERE active;
