-- 035: comments inbox, engagement plugs, public API keys and webhooks, client workspaces.
--
-- Every table carries org_id so each workspace sees only its own rows; the API, the inbox and
-- the plugs read the organisation from the signed-in user or from the API key, never from a
-- request parameter.

-- ------------------------------------------------------------------------------ comments inbox
CREATE TABLE IF NOT EXISTS social_comments (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL REFERENCES organisations(id),
  target_id      BIGINT NOT NULL REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  platform       TEXT NOT NULL,
  external_id    TEXT NOT NULL,
  parent_id      TEXT NOT NULL DEFAULT '',
  author         TEXT NOT NULL DEFAULT '',
  author_handle  TEXT NOT NULL DEFAULT '',
  body           TEXT NOT NULL DEFAULT '',
  url            TEXT NOT NULL DEFAULT '',
  posted_at      TEXT NOT NULL DEFAULT '',
  status         TEXT NOT NULL DEFAULT 'new'
                 CHECK (status IN ('new', 'read', 'replied', 'archived')),
  reply_text     TEXT NOT NULL DEFAULT '',
  reply_id       TEXT NOT NULL DEFAULT '',
  replied_by     BIGINT REFERENCES users(id),
  replied_at     TIMESTAMPTZ,
  fetched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (platform, external_id, target_id)
);
CREATE INDEX IF NOT EXISTS idx_social_comments_inbox
  ON social_comments (org_id, status, fetched_at DESC);

-- When each target's comments were last read, so the sweep spaces its API calls.
ALTER TABLE social_platform_targets
  ADD COLUMN IF NOT EXISTS comments_checked_at TIMESTAMPTZ;
ALTER TABLE social_platform_targets
  ADD COLUMN IF NOT EXISTS comments_error TEXT NOT NULL DEFAULT '';

-- ------------------------------------------------------------------------------------- plugs
CREATE TABLE IF NOT EXISTS social_plugs (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL REFERENCES organisations(id),
  name         TEXT NOT NULL,
  platform     TEXT NOT NULL DEFAULT '',          -- '' = any platform
  metric       TEXT NOT NULL,                     -- likes | reposts | comments | views | score
  threshold    INTEGER NOT NULL CHECK (threshold > 0),
  action       TEXT NOT NULL CHECK (action IN ('repost', 'reply', 'crosspost')),
  reply_text   TEXT NOT NULL DEFAULT '',
  -- crosspost: the destinations a winning post is re-published to, as a new item.
  destination_ids BIGINT[] NOT NULL DEFAULT '{}',
  auto_approve BOOLEAN NOT NULL DEFAULT false,
  within_days  INTEGER NOT NULL DEFAULT 7 CHECK (within_days BETWEEN 1 AND 60),
  enabled      BOOLEAN NOT NULL DEFAULT true,
  created_by   BIGINT REFERENCES users(id),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_social_plugs_org ON social_plugs (org_id, enabled);

CREATE TABLE IF NOT EXISTS social_plug_runs (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL REFERENCES organisations(id),
  plug_id    BIGINT NOT NULL REFERENCES social_plugs(id) ON DELETE CASCADE,
  target_id  BIGINT NOT NULL REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  status     TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'done', 'failed')),
  value      INTEGER NOT NULL DEFAULT 0,
  detail     TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (plug_id, target_id)                     -- a plug fires once per post, ever
);

-- -------------------------------------------------------------------------- public API keys
CREATE TABLE IF NOT EXISTS api_keys (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL REFERENCES organisations(id),
  name         TEXT NOT NULL,
  prefix       TEXT NOT NULL,                     -- first characters, shown in the UI
  key_hash     TEXT NOT NULL UNIQUE,              -- sha256 of the whole key; the key is never stored
  scopes       TEXT[] NOT NULL DEFAULT '{read}',  -- read | write | publish
  created_by   BIGINT REFERENCES users(id),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at TIMESTAMPTZ,
  revoked_at   TIMESTAMPTZ
);

-- ------------------------------------------------------------------------------- webhooks
CREATE TABLE IF NOT EXISTS webhook_endpoints (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL REFERENCES organisations(id),
  url        TEXT NOT NULL,
  secret_ciphertext TEXT NOT NULL,
  events     TEXT[] NOT NULL DEFAULT '{}',        -- empty = every event
  enabled    BOOLEAN NOT NULL DEFAULT true,
  created_by BIGINT REFERENCES users(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL REFERENCES organisations(id),
  endpoint_id   BIGINT NOT NULL REFERENCES webhook_endpoints(id) ON DELETE CASCADE,
  event         TEXT NOT NULL,
  event_key     TEXT NOT NULL,                    -- what happened, so it is delivered once
  payload       JSONB NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'delivered', 'failed')),
  attempts      INTEGER NOT NULL DEFAULT 0,
  response_code INTEGER,
  last_error    TEXT NOT NULL DEFAULT '',
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  delivered_at  TIMESTAMPTZ,
  UNIQUE (endpoint_id, event_key)
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_org
  ON webhook_deliveries (org_id, created_at DESC);

-- How far the event sweep has read the publishing tables, per organisation.
CREATE TABLE IF NOT EXISTS webhook_cursors (
  org_id     BIGINT PRIMARY KEY REFERENCES organisations(id),
  read_until TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------------------ client workspaces
-- A workspace is an organisation. A membership is what lets a user switch into one; the
-- user's own `users.org_id` is the workspace they are in now.
CREATE TABLE IF NOT EXISTS org_memberships (
  user_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  org_id     BIGINT NOT NULL REFERENCES organisations(id) ON DELETE CASCADE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, org_id)
);
-- Everyone is a member of the workspace they are already in.
INSERT INTO org_memberships (user_id, org_id)
SELECT id, org_id FROM users WHERE org_id IS NOT NULL
ON CONFLICT DO NOTHING;
