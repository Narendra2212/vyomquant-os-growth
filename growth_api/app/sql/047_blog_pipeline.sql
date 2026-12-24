-- ---------------------------------------------------------------------------------------------
-- 047 — The blog section of the content pipeline.
--
-- One row is one article somebody wants: first an idea, then a request the worker is writing, then
-- the article it became. The article itself is not here. It is a `social_platform_targets` row like
-- every other post, so approval, scheduling and publishing have one implementation; `target_id`
-- points at it. A row with a `target_id` from the start asks for that article to be rewritten.
--
-- Additive and idempotent.
-- ---------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS blog_requests (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id) ON DELETE CASCADE,
  article_type  TEXT NOT NULL,
  topic         TEXT NOT NULL,
  notes         TEXT NOT NULL DEFAULT '',
  with_slides   BOOLEAN NOT NULL DEFAULT true,
  -- For a news article: the story whose reports it is written from.
  story_id      BIGINT REFERENCES crypto_news_stories(id) ON DELETE SET NULL,
  target_id     BIGINT REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  status        TEXT NOT NULL DEFAULT 'idea'
                CHECK (status IN ('idea', 'queued', 'writing', 'done', 'failed', 'dismissed')),
  detail        TEXT NOT NULL DEFAULT '',
  created_by    BIGINT REFERENCES users(id) ON DELETE SET NULL,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS blog_requests_org_idx
  ON blog_requests (org_id, status, created_at DESC);
