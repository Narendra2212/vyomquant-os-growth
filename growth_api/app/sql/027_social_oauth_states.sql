-- v27: the OAuth `state` values this application has issued and is waiting for.
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup, so each statement is a no-op the second time.
--
-- WHY THIS IS A TABLE AND NOT A SIGNED COOKIE.
--
-- `state` exists to stop a CSRF: an OAuth callback is a GET that a third party can cause the
-- operator's browser to make, and without it an attacker who begins their own authorisation and
-- then tricks an admin into visiting the resulting callback attaches *the attacker's* account to
-- this organisation. Every campaign then publishes to it.
--
-- A signed cookie would prove the value had not been tampered with. It would not give
-- single-use, which is the property that matters most here: a callback URL sits in browser
-- history, in a referrer header and in any proxy log it passed through, and replaying it must
-- not connect anything a second time. `used_at` plus the UPDATE ... WHERE used_at IS NULL in
-- `oauth.claim_state` is what makes the single use atomic, so two concurrent replays cannot both
-- win.
--
-- The row also carries the organisation and the person who began the flow, which a cookie could
-- not be trusted for: that is what lets the callback refuse a code that came back for a
-- different organisation than the one that asked.

CREATE TABLE IF NOT EXISTS social_oauth_states (
  -- The random value sent to the platform and returned on the callback. Primary key because it
  -- is the only thing the callback can be looked up by, and a duplicate would be a collision in
  -- 32 bytes of urlsafe randomness.
  state         TEXT PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  platform      TEXT NOT NULL,
  started_by    BIGINT REFERENCES users(id),
  -- PKCE verifier for the platforms that use it, empty for those that do not. Not a credential
  -- in the usual sense -- it is single-use and worthless after the exchange -- but it is still
  -- never rendered, and the row is deleted once spent.
  code_verifier TEXT NOT NULL DEFAULT '',
  -- Set by `claim_state`. A spent state stays in the table until `prune` removes it, so a replay
  -- can be *refused* rather than silently not matching -- the operator gets "this was already
  -- used" instead of "not found", which is the difference between a clear answer and a mystery.
  used_at       TIMESTAMPTZ,
  expires_at    TIMESTAMPTZ NOT NULL,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_social_oauth_states_expiry
  ON social_oauth_states (expires_at);
CREATE INDEX IF NOT EXISTS idx_social_oauth_states_org
  ON social_oauth_states (org_id, platform, created_at DESC);

-- ---------------------------------------------------------------------------------------------
-- social_accounts: `oauth` becomes a connection mode
-- ---------------------------------------------------------------------------------------------
-- `connection_mode` arrived in 023 as free text with a default of 'api', so no constraint has to
-- change for 'oauth' to be storable. This is a comment rather than a statement because there is
-- genuinely nothing to alter -- recorded so the next reader does not go looking for the missing
-- migration that added it.
