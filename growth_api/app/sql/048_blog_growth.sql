-- ---------------------------------------------------------------------------------------------
-- 048 — What the blog learns after publishing.
--
--   blog_search_days     clicks and impressions of one article on one day, from Google Search Console
--   blog_search_queries  the searches of the last 28 days. An empty slug is the whole website
--   blog_search_state    when Search Console was last read, and why it could not be
--   blog_rules           what a reviewer told the writer to keep to in every article
--   blog_requests        `revises`: write a newer version of an article that is live
--
-- The numbers are totals per page and per search. Google gives nothing about a person.
-- Additive and idempotent.
-- ---------------------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS blog_search_days (
  slug         TEXT NOT NULL,
  day          DATE NOT NULL,
  clicks       INTEGER NOT NULL,
  impressions  INTEGER NOT NULL,
  position     REAL NOT NULL,
  PRIMARY KEY (slug, day)
);

CREATE TABLE IF NOT EXISTS blog_search_queries (
  slug         TEXT NOT NULL,
  query        TEXT NOT NULL,
  clicks       INTEGER NOT NULL,
  impressions  INTEGER NOT NULL,
  position     REAL NOT NULL,
  PRIMARY KEY (slug, query)
);

CREATE TABLE IF NOT EXISTS blog_search_state (
  id         SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  synced_at  TIMESTAMPTZ,
  error      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS blog_rules (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL REFERENCES organisations(id) ON DELETE CASCADE,
  rule        TEXT NOT NULL,
  created_by  BIGINT REFERENCES users(id) ON DELETE SET NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE blog_requests ADD COLUMN IF NOT EXISTS revises
  BIGINT REFERENCES social_platform_targets(id) ON DELETE CASCADE;
ALTER TABLE blog_requests ADD COLUMN IF NOT EXISTS only_snippet BOOLEAN NOT NULL DEFAULT false;
