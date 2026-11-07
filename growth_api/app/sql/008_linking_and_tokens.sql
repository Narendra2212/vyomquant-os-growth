-- v8: creator-to-SaaS-account linking, classification history, and the Creator_Token lifecycle.
-- Requirements 8.8, 9.6, 9.8, 16.1, 22.9.
--
-- What this file is actually for is three partial unique indexes. R9.6 and R16.1 are both
-- "at most one of these at a time" rules, and both are stated here as constraints rather than as
-- checks in linking.py and tokens.py, because a check in application code loses to a race between
-- two requests, to a psql session, and to the next person who adds a second write path. A double
-- confirmed link misclassifies a referrer and underpays a creator; a second live token defeats
-- revocation. Neither can be allowed to depend on remembering to look first.
--
-- Idempotent, because it has to be. migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, inside an advisory lock. So this file re-executes
-- forever, and every statement below converges: ADD COLUMN / CREATE TABLE / CREATE UNIQUE INDEX
-- IF NOT EXISTS, a backfill guarded on its own column being NULL, DROP CONSTRAINT IF EXISTS then
-- ADD for every CHECK (the pattern 002 already uses for drafts_kind_check), and a NOT EXISTS
-- guard on the one INSERT.
--
-- Strictly additive. Nothing an earlier file reads is dropped or narrowed -- 002 ends with
-- CREATE OR REPLACE VIEW affiliate_stats and re-executes on every boot too, so a destructive
-- statement here would mean the application never starts again. In particular affiliates.token
-- stays: creator_tokens becomes the authority and affiliates.token becomes a mirror of the
-- current active token, because invite_affiliate, /contract/{token} and the payout statement
-- email all build links from it.

-- ---------------------------------------------------------------------------------------------
-- affiliates: referrer kind and the confirmed-account mirror
-- ---------------------------------------------------------------------------------------------
-- The columns go on bare and the DEFAULT, the NOT NULL and the CHECK follow as their own
-- statements, which is 005's house style and is not decoration: ADD COLUMN IF NOT EXISTS is
-- skipped entirely once the column exists, so anything expressed as a clause of it can never be
-- corrected on a database that already ran an earlier revision of this file, and a named CHECK
-- added separately can.

ALTER TABLE affiliates
  ADD COLUMN IF NOT EXISTS kind            TEXT,   -- 'creator' | 'user_referrer'
  ADD COLUMN IF NOT EXISTS saas_account_id TEXT;   -- confirmed link, mirrored here for joins

-- 'creator' for every pre-feature row, because every existing affiliates row was created by the
-- creator programme: apply_affiliate and invite_affiliate are the only writers today. A
-- user_referrer row only appears once linking.py starts writing them.
ALTER TABLE affiliates ALTER COLUMN kind SET DEFAULT 'creator';
UPDATE affiliates SET kind = 'creator' WHERE kind IS NULL;
ALTER TABLE affiliates ALTER COLUMN kind SET NOT NULL;

ALTER TABLE affiliates DROP CONSTRAINT IF EXISTS affiliates_kind_check;
ALTER TABLE affiliates ADD  CONSTRAINT affiliates_kind_check
  CHECK (kind IN ('creator','user_referrer'));

-- saas_account_id is a mirror of the confirmed link_registry row, not the authority, so it is
-- deliberately not unique here: R9.6 is enforced below, and a second uniqueness point on a
-- derived column would turn a mirror that drifted into a failed write on an unrelated path.
CREATE INDEX IF NOT EXISTS idx_affiliates_saas_account
  ON affiliates (saas_account_id) WHERE saas_account_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- link_registry: proposed, confirmed and rejected creator-to-account links
-- ---------------------------------------------------------------------------------------------
-- A proposed row classifies nobody (R9.2). An email match between affiliates.email and a SaaS
-- account lands here as 'proposed' and stays there until a creator confirms it through
-- Creator_Portal or an admin confirms it in the admin area (R9.1), because trusting an address
-- match would let anyone who signs up with a creator's email collect that creator's rate.

CREATE TABLE IF NOT EXISTS link_registry (
  id              BIGSERIAL PRIMARY KEY,
  affiliate_id    BIGINT NOT NULL REFERENCES affiliates(id),
  account_id      TEXT NOT NULL,          -- SaaS_Platform account identifier
  state           TEXT NOT NULL,          -- 'proposed' | 'confirmed' | 'rejected'
  proposed_by     TEXT,                   -- 'email_match' | 'admin' | 'creator'
  confirmed_at    TIMESTAMPTZ,
  confirmed_by    BIGINT REFERENCES users(id),
  confirm_token   TEXT,                   -- the Creator_Token used, for the creator path (R9.8)
  confirm_ip_hash TEXT,                   -- _h() of the request source address (R9.8)
  created_at      TIMESTAMPTZ DEFAULT now()
);

ALTER TABLE link_registry DROP CONSTRAINT IF EXISTS link_registry_state_check;
ALTER TABLE link_registry ADD  CONSTRAINT link_registry_state_check
  CHECK (state IN ('proposed','confirmed','rejected'));

-- R9.6, both directions, as constraints rather than as code.
--
-- The registry holds at most one confirmed account per affiliate AND at most one affiliate per
-- confirmed account. Two rules, so two indexes: one index on the pair would permit a creator to
-- hold two confirmed accounts and an account to be claimed by two creators, which is exactly the
-- double link that misclassifies a referrer. Together they make the confirmed subset a partial
-- bijection between affiliates and SaaS accounts (Property 27).
--
-- Both are partial on state = 'confirmed', and the predicate is the other half of the design:
-- proposed and rejected rows must be free to pile up. Several email matches may propose links to
-- one account, an admin may reject a proposal and a later one may be confirmed, and the history
-- of all of it stays on the table. Only the confirmed state is exclusive.
CREATE UNIQUE INDEX IF NOT EXISTS uq_link_affiliate_confirmed
  ON link_registry (affiliate_id) WHERE state = 'confirmed';
CREATE UNIQUE INDEX IF NOT EXISTS uq_link_account_confirmed
  ON link_registry (account_id)   WHERE state = 'confirmed';

-- The confirmed lookups ride the two unique indexes above. These cover the all-states reads:
-- propose_link looking for an existing proposal for an affiliate, and unmatched() listing the
-- proposals attached to a queued account.
CREATE INDEX IF NOT EXISTS idx_link_registry_affiliate ON link_registry (affiliate_id);
CREATE INDEX IF NOT EXISTS idx_link_registry_account   ON link_registry (account_id);

-- ---------------------------------------------------------------------------------------------
-- classification_history: R8.8
-- ---------------------------------------------------------------------------------------------
-- Append-only. `was` is NULL for a referrer's first recorded classification; `now_is` is never
-- NULL, so a row always states what the classification became. Keyed on account_id rather than
-- affiliate_id because a referrer is classified before any affiliate row is linked to it -- that
-- is the whole point of the Unmatched_Queue -- and a column that could not be filled at write
-- time would make the first and most interesting transition unrecordable.

CREATE TABLE IF NOT EXISTS classification_history (
  id          BIGSERIAL PRIMARY KEY,
  account_id  TEXT NOT NULL,
  was         TEXT,                      -- NULL on first classification
  now_is      TEXT NOT NULL,
  actor_id    BIGINT REFERENCES users(id),
  actor_note  TEXT,
  changed_at  TIMESTAMPTZ DEFAULT now()
);

-- Ordered replay of one account's transitions, which is how the history is read.
CREATE INDEX IF NOT EXISTS idx_classification_history_account
  ON classification_history (account_id, changed_at);

-- ---------------------------------------------------------------------------------------------
-- creator_tokens: the Creator_Token authority
-- ---------------------------------------------------------------------------------------------
-- affiliates.token is a single column with a UNIQUE constraint, which cannot express "this token
-- was revoked on this date by this person for this reason". This table can, and it keeps revoked
-- tokens rather than deleting them, so a 404 from the portal has a recorded cause.

CREATE TABLE IF NOT EXISTS creator_tokens (
  id            BIGSERIAL PRIMARY KEY,
  affiliate_id  BIGINT NOT NULL REFERENCES affiliates(id),
  token         TEXT NOT NULL UNIQUE,
  issued_at     TIMESTAMPTZ DEFAULT now(),
  issued_by     BIGINT REFERENCES users(id),
  revoked_at    TIMESTAMPTZ,
  revoked_by    BIGINT REFERENCES users(id),
  revoke_reason TEXT
);

-- R16.1, structurally: at most one unrevoked token per affiliate. Partial on revoked_at IS NULL,
-- so any number of revoked tokens may sit alongside the one live token and the audit trail does
-- not have to be destroyed to rotate.
--
-- This is what makes rotation safe rather than careful. tokens.rotate issues the new token and
-- revokes the previous one in a single transaction; if the revoke were omitted, dropped by a
-- failed branch or lost to a concurrent rotation, the commit fails here instead of leaving two
-- working tokens, one of which nobody knows about.
CREATE UNIQUE INDEX IF NOT EXISTS uq_creator_tokens_active
  ON creator_tokens (affiliate_id) WHERE revoked_at IS NULL;

-- Resolution reads the live token by value (ScopedAccessor.for_token), which the UNIQUE on token
-- already serves. This covers the per-affiliate history listing.
CREATE INDEX IF NOT EXISTS idx_creator_tokens_affiliate
  ON creator_tokens (affiliate_id, issued_at DESC);

-- ---------------------------------------------------------------------------------------------
-- One-time adoption of the existing single-column tokens
-- ---------------------------------------------------------------------------------------------
-- affiliates.token already holds live tokens, and the creators holding them have working
-- /p/{token} and /contract/{token} links. Those links must keep working the moment creator_tokens
-- becomes the authority, so every existing token is carried over as an active row here. Without
-- this insert, resolve() finds nothing and every current creator's portal 404s on deploy.
--
-- issued_at falls to now(), the adoption time, because the real issue time was never recorded.
-- issued_by stays NULL for the same reason; a value invented here would be a false audit record.
--
-- Two guards, because this statement runs on every boot and a unique violation in it would be a
-- permanent startup failure rather than a bad row:
--
--   1. NOT EXISTS on the token value -- the replay guard. After the first application every
--      affiliates.token is already present, so the SELECT returns no rows and the statement is a
--      no-op. It stays a no-op after a rotation too: rotate writes the new token here and mirrors
--      it to affiliates.token, so the mirror's value is always one that exists in this table.
--   2. NOT EXISTS on an active row for the affiliate -- the uq_creator_tokens_active guard. If
--      the mirror ever disagrees with the authority (a token written straight to affiliates.token
--      by hand, a rotation whose mirror update was rolled back), adopting it would be a second
--      active token for that affiliate and would raise. Skipping is the conservative answer:
--      revoking the live token to make room would lock a creator out of their portal on a boot,
--      to resolve a disagreement this file cannot interpret. tokens.rotate reconciles the mirror
--      the next time it runs.
--
-- ON CONFLICT DO NOTHING closes the last gap: migrate.run()'s advisory lock serialises migrating
-- processes but not a live tokens.issue racing the guards above under READ COMMITTED.
INSERT INTO creator_tokens (affiliate_id, token)
SELECT a.id, a.token
  FROM affiliates a
 WHERE a.token IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM creator_tokens t WHERE t.token = a.token)
   AND NOT EXISTS (SELECT 1 FROM creator_tokens t
                    WHERE t.affiliate_id = a.id AND t.revoked_at IS NULL)
ON CONFLICT DO NOTHING;
