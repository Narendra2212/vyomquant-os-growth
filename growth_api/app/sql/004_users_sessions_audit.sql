-- v4: team accounts, sessions, login throttling, audit trail
CREATE TABLE IF NOT EXISTS users (
  id            BIGSERIAL PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE,              -- stored lower-case; may be a plain username for the bootstrap owner
  name          TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('owner','admin','editor','viewer')),
  password_hash TEXT,                              -- NULL until the invite is accepted
  active        BOOLEAN NOT NULL DEFAULT true,
  invite_token_hash TEXT,
  invite_expires_at TIMESTAMPTZ,
  created_at    TIMESTAMPTZ DEFAULT now(),
  last_login_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash  TEXT PRIMARY KEY,
  user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at  TIMESTAMPTZ DEFAULT now(),
  expires_at  TIMESTAMPTZ NOT NULL,
  ip_hash     TEXT,
  user_agent  TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS login_attempts (
  id         BIGSERIAL PRIMARY KEY,
  login      TEXT NOT NULL,
  ip_hash    TEXT,
  ok         BOOLEAN NOT NULL,
  at         TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_login_attempts ON login_attempts(login, at);

CREATE TABLE IF NOT EXISTS audit_log (
  id         BIGSERIAL PRIMARY KEY,
  user_id    BIGINT REFERENCES users(id),
  action     TEXT NOT NULL,
  target     TEXT,
  detail     TEXT,
  at         TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at DESC);

ALTER TABLE drafts ADD COLUMN IF NOT EXISTS decided_by BIGINT REFERENCES users(id);
ALTER TABLE payouts ADD COLUMN IF NOT EXISTS paid_by BIGINT REFERENCES users(id);
