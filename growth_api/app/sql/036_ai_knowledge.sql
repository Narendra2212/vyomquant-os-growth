-- 036: extra knowledge for the content AI, edited in the app (Setup -> AI knowledge).
-- The base knowledge ships as markdown in growth_api/app/data/knowledge/; these rows add to it
-- (a new feature, a policy change) without a deploy.
CREATE TABLE IF NOT EXISTS ai_knowledge_entries (
  id          BIGSERIAL PRIMARY KEY,
  title       TEXT NOT NULL,
  body        TEXT NOT NULL,
  tags        TEXT NOT NULL DEFAULT '',
  channels    TEXT NOT NULL DEFAULT '',
  always      BOOLEAN NOT NULL DEFAULT false,
  enabled     BOOLEAN NOT NULL DEFAULT true,
  updated_by  BIGINT REFERENCES users(id) ON DELETE SET NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
