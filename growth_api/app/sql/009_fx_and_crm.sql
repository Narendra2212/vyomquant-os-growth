-- v9: the Fx_Rate_Record cache and the CRM person-identity authority.
-- Requirements 6.6, 19.3, 19.4, 22.9.
--
-- Idempotent, because it has no choice. migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, inside one advisory lock and one transaction, so
-- this file re-executes forever and every statement below is written to be a no-op on its second
-- and ten-thousandth application (R22.9): CREATE TABLE IF NOT EXISTS for the two tables, and the
-- DROP CONSTRAINT IF EXISTS then ADD pair that 002 uses for drafts_kind_check and 005 uses
-- throughout for every named CHECK. There is no backfill here and nothing to guard one on -- both
-- tables are new, so neither has a pre-feature row to repair.
--
-- Strictly additive. Nothing an earlier file reads is dropped or narrowed: 001 ends with
-- CREATE OR REPLACE VIEW funnel_last_30d AS ... FROM product_events and 002 rebuilds
-- affiliate_stats, both on every boot, so a destructive statement here would make migrate.run()
-- raise and the application would never start again.
--
-- The design orders this file after 005, and that dependency is on 005's *meaning* rather than on
-- any object it creates. commissions.fx_rate, fx_source, fx_observed_at and fx_rate_date are the
-- copy carried on each commission row, and fx_rates below is the source that copy is taken from;
-- the copy exists so a commission still explains itself after a rate row here is corrected. No
-- statement in this file references a 005 object, so neither ordering could fail.

-- ---------------------------------------------------------------------------------------------
-- fx_rates: one rate per currency pair per publication day (R6.6)
-- ---------------------------------------------------------------------------------------------
-- A cache and a ledger at the same time, which is what decides the columns beyond the three that
-- form the key. fx.py records all of them on one lookup:
--
--   rate         the number applied to a commission base.
--   source       which provider said so, e.g. 'frankfurter.dev/ecb'. The provider is
--                configuration (FX_RATE_BASE_URL), so a rate with no attributed source cannot be
--                audited later -- two rows for the same day from two providers are two different
--                claims, and only the stored identifier distinguishes them.
--   observed_at  the publication timestamp the source RETURNED, never the date requested. A
--                weekend or an ECB holiday is not a failure: the source answers with the rates
--                published on or before that date. Recording what came back rather than what was
--                asked for is what makes this row true regardless of the provider's gap-filling
--                rule.
--   fetched_at   when Growth_OS made the call. Not interchangeable with observed_at and not
--                redundant: one says how old the rate is, the other how old the cache entry is,
--                and a staleness question needs both.
--
-- The primary key is the idempotency mechanism for the whole FX lookup. One lookup serves every
-- commission for that pair and that day, so every commission computed against a day is computed
-- from the same number and the computation is deterministic -- and the multi-currency tests of
-- R22.4 run with no network at all by seeding rows here.
--
-- rate_date is the *returned* publication date, so the key counts published rates rather than
-- requests: several requested dates (a Saturday, a Sunday, the holiday Monday) legitimately map
-- onto the one Friday row, which is the intended collapse and not a lost lookup. It also means a
-- corrected rate is an UPDATE of one row and can never be a second row for the same day.

CREATE TABLE IF NOT EXISTS fx_rates (
  base        CHAR(3) NOT NULL,           -- 1 base = rate quote
  quote       CHAR(3) NOT NULL,
  rate_date   DATE    NOT NULL,           -- the publication date the source returned
  rate        NUMERIC(20,10) NOT NULL,
  source      TEXT    NOT NULL,           -- provider identifier, e.g. 'frankfurter.dev/ecb'
  observed_at TIMESTAMPTZ NOT NULL,       -- publication timestamp as returned by the source
  fetched_at  TIMESTAMPTZ DEFAULT now(),  -- when this side called
  PRIMARY KEY (base, quote, rate_date)
);

-- The CHECK the design singles out, and the reason it belongs in the database rather than only in
-- fx.py: a zero rate produces a zero commission and a negative rate produces a sign-flipped one,
-- and both arrive looking like arithmetic rather than like an error -- nobody re-examines a
-- creator's zero. fx.py does raise RateUnavailable on a rate that is zero, negative or
-- non-numeric, but a seeded test row, a psql session, a Backfill or the next provider adapter
-- reaches this table without passing through it. This is the last place that can refuse the
-- value. 005 refuses the same thing on the copy (commissions_fx_rate_check), because copies drift.
--
-- It also refuses a rate too small for the column to hold: NUMERIC(20,10) rounds 1e-11 to zero on
-- insert, and the check then rejects it instead of storing a zero that reads as a real rate.
--
-- Added as a separate named statement rather than as a clause of the CREATE TABLE above, which is
-- the house style 005 through 008 establish and which is load bearing in both directions here:
-- CREATE TABLE IF NOT EXISTS is skipped entirely once the table exists, so a predicate written
-- inline can never be corrected on a database that already ran an earlier revision of this file,
-- while a named constraint dropped and re-added converges on that database too.
ALTER TABLE fx_rates DROP CONSTRAINT IF EXISTS fx_rates_rate_check;
ALTER TABLE fx_rates ADD  CONSTRAINT fx_rates_rate_check
  CHECK (rate > 0);

-- Shape only, matching 005's payments_currency_check: the table of valid ISO 4217 codes lives in
-- money.py, and a copy here would be a second list to keep current.
--
-- What it protects is the primary key's meaning. CHAR(3) does not fold case, so without this a
-- lower-cased 'usd' and an upper-cased 'USD' are two different rows for the same pair on the same
-- day -- two cache entries, two answers, and the "one lookup serves every commission" guarantee
-- gone, silently. Refusing the write is better than holding both.
--
-- CHAR(3) pads a short value with blanks and the cast to text for the match strips them, so 'IN'
-- is refused here rather than passing as 'IN '.
ALTER TABLE fx_rates DROP CONSTRAINT IF EXISTS fx_rates_currency_check;
ALTER TABLE fx_rates ADD  CONSTRAINT fx_rates_currency_check
  CHECK (base ~ '^[A-Z]{3}$' AND quote ~ '^[A-Z]{3}$');

-- No secondary index, deliberately. rate_for() reads by the full key, and the primary key's btree
-- also serves a "most recent rate for this pair" range scan on its (base, quote) prefix, so a
-- second index would cost every write to answer a query that is already answered.

-- ---------------------------------------------------------------------------------------------
-- crm_links: one Twenty CRM person per email address, decided here (R19.3, R19.4)
-- ---------------------------------------------------------------------------------------------
-- R19.4 is "at most one Twenty person record per email address", and this primary key is where
-- that is decided. The design examined the two alternatives and both lose:
--
--   * A unique constraint on Twenty's emails.primaryEmail. `emails` is a composite standard field
--     and uniqueness on it is not dependably available across Twenty versions -- and it would put
--     the guarantee R19.4 states into a remote system's configuration, which this repository
--     cannot test, assert or even observe.
--   * A bare remote lookup-then-create. It is a race, and no care in the client removes it: the
--     check and the create are two round trips, so two deliveries of one profile change can both
--     observe "absent" and both create. That is precisely the duplicate R19.4 forbids.
--
-- So the claim is made locally, first. crmsync.sync_person opens with
--   INSERT INTO crm_links (email_lower) VALUES (lower(email)) ON CONFLICT DO NOTHING
--     RETURNING email_lower
-- after which the row either already existed or that statement created it, and which of the two
-- happened is decided once by PostgreSQL's serialisation rather than by the network's ordering.
-- The remote lookup that follows is then only a one-time reconciliation for people who existed in
-- Twenty before this feature; it is not what establishes uniqueness, so its result arriving twice
-- or late cannot create a second person.
--
-- email_lower, not email, and that is the key's whole point. R19.3 keys the person record on the
-- lower-cased address, so a raw-address key would admit 'A@x.com' and 'a@x.com' as two claims on
-- one CRM person -- the same duplicate in different letters. Storing the already-lowered value
-- rather than indexing lower(email) keeps the written form and the key form the same string, so
-- no writer can insert one and look up the other; lower() is applied by the caller, which is what
-- Property 17 generates arbitrary case variations to check.

CREATE TABLE IF NOT EXISTS crm_links (
  email_lower      TEXT PRIMARY KEY,                 -- lower(email); the R19.4 authority
  twenty_person_id TEXT,                             -- NULL while the claim is unreconciled
  state            TEXT NOT NULL DEFAULT 'claimed',  -- 'claimed' | 'linked' | 'failed'
  attempts         INTEGER NOT NULL DEFAULT 0,       -- bounded by CRM_SYNC_MAX_ATTEMPTS (R19.5)
  last_error       TEXT,                             -- the redacted message from the last failure
  created_at       TIMESTAMPTZ DEFAULT now(),
  synced_at        TIMESTAMPTZ                       -- set when the row reaches 'linked'
);

-- twenty_person_id is deliberately not unique. Twenty's `emails` field carries a primary address
-- and additional ones, so two Growth_OS claims -- one per address -- can legitimately reconcile
-- to the same person. A unique index would refuse the second link and leave that row stuck in
-- 'claimed' being retried forever, to prevent something that is not a duplicate: R19.4 bounds
-- person records per email, not emails per person.

-- The defaults are pinned as their own statements for the CREATE TABLE IF NOT EXISTS reason given
-- above -- the declaration is skipped once the table exists, so on a database that ran an earlier
-- revision of this file these are the only statements that can repair them. They are load
-- bearing: sync_person's claiming INSERT names email_lower and nothing else, so state and attempts
-- come from these defaults, and without them every claim would raise a NOT NULL violation.
ALTER TABLE crm_links ALTER COLUMN state    SET DEFAULT 'claimed';
ALTER TABLE crm_links ALTER COLUMN attempts SET DEFAULT 0;

-- The three states a claim can hold, and no fourth. 'claimed' is a local claim with no reconciled
-- person id; 'linked' carries twenty_person_id and is PATCHed on every later name or subscription
-- change (R19.1, R19.2); 'failed' is the recorded final outcome once CRM_SYNC_MAX_ATTEMPTS is
-- reached (R19.5), alongside a dead-letter row in 007's ingest_dead_letters (R19.6).
--
-- A mistyped state is refused at write time rather than becoming a fourth class that
-- sync_person's branch on state would treat as one of the three. Separate named statement, DROP
-- then ADD, so a later revision can correct the vocabulary -- which an inline clause could not.
ALTER TABLE crm_links DROP CONSTRAINT IF EXISTS crm_links_state_check;
ALTER TABLE crm_links ADD  CONSTRAINT crm_links_state_check
  CHECK (state IN ('claimed','linked','failed'));

-- No secondary index here either. Every access is by the primary key: sync_person claims, reads
-- and updates one row per email. A listing of 'failed' rows for an admin would be a sequential
-- scan of a table with one row per synced person, which is cheaper than an index maintained on
-- every claim for a reader that does not exist yet.
