-- v7: Event_Ingest -- Event_Id de-duplication, the dead-letter store and the divergence ledger.
-- Requirements 3.1, 3.2, 3.6, 5.4, 5.6, 22.9.
--
-- Strictly additive, for the same two reasons 005 records and under the same constraint:
-- migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, inside one advisory lock and one transaction. So
--
--   1. this file re-executes forever -- every statement below is written to be a no-op on its
--      second and ten-thousandth application (R22.9), and
--   2. nothing an earlier file reads is dropped. 001 ends with
--      CREATE OR REPLACE VIEW funnel_last_30d AS ... FROM product_events, and 002 rebuilds
--      affiliate_stats, both on every boot; a drop here would make migrate.run() raise and the
--      application would never start again.
--
-- Nothing in this file depends on 005 or 006. It is ordered after them only by its number.

-- ---------------------------------------------------------------------------------------------
-- product_events gains the delivery-identity columns
-- ---------------------------------------------------------------------------------------------
-- event_id is the deterministic digest the Webhook_Bridge supplies (R3.1): a hash over the facts
-- identifying the source row change, not a random value. That is what makes a redelivery and a
-- Backfill row for an already-delivered change compute the *same* id and collide on the index
-- below instead of booking a second payment (R3.2, R5.2).
--
-- It stays nullable, and there is no backfill for it. Every product_events row written before this
-- feature has no Event_Id and no value could be invented for one -- the digest is over source-row
-- facts this side never saw, so any value put there would be a fabrication that the recomputation
-- in Event_Ingest would then flag as a mismatch. A NOT NULL promotion would also break the one
-- existing writer, main.py's POST /events, which inserts naming only
-- (user_email, event, props), until task 5.2 rewrites it.
--
-- source_ts is the SaaS_Platform row timestamp, kept beside occurred_at (the ingest timestamp)
-- rather than overwriting it, because R5.6's delivery lag is the difference between the two. One
-- column cannot express a lag.
--
-- id_mismatch records the Event_Id verification decision: Event_Ingest recomputes the digest and,
-- on a mismatch, accepts the event and sets this flag rather than rejecting. The unique index
-- below and uq_commissions_live_payment already hold the money invariant, so a drifted id cannot
-- double-pay, while rejecting would discard a real payment over a formatting difference between
-- two repositories. The flag is what makes that drift visible on /admin/reconciliation instead of
-- silent.

ALTER TABLE product_events
  ADD COLUMN IF NOT EXISTS event_id    TEXT,          -- deterministic digest; NULL on pre-feature rows
  ADD COLUMN IF NOT EXISTS source      TEXT NOT NULL DEFAULT 'webhook',
  ADD COLUMN IF NOT EXISTS source_ts   TIMESTAMPTZ,   -- the SaaS row timestamp, for R5.6
  ADD COLUMN IF NOT EXISTS id_mismatch BOOLEAN NOT NULL DEFAULT false;

-- The inline NOT NULL DEFAULT above is the fast path: since PostgreSQL 11 it is a metadata-only
-- change, so neither column rewrites this table however large it has grown. The statements below
-- are the convergence path, and they are separate statements rather than clauses of ADD COLUMN
-- because ADD COLUMN IF NOT EXISTS is skipped entirely once the column exists -- on a database
-- where an earlier revision of this file added either column bare, the ADD above does nothing and
-- only these repair it. In the normal case each UPDATE matches zero rows and each ALTER is a
-- no-op, which is the point.
ALTER TABLE product_events ALTER COLUMN source      SET DEFAULT 'webhook';
ALTER TABLE product_events ALTER COLUMN id_mismatch SET DEFAULT false;

-- Guarded on the column being filled, never on a sibling standing in for it: the promotion that
-- follows needs every NULL in *that* column gone, and a guard on another column could leave one
-- behind and turn the promotion into a startup crash. 'webhook' is the truthful value for an
-- existing row -- POST /events is the only writer product_events has ever had.
UPDATE product_events SET source      = 'webhook' WHERE source      IS NULL;
UPDATE product_events SET id_mismatch = false     WHERE id_mismatch IS NULL;

ALTER TABLE product_events ALTER COLUMN source      SET NOT NULL;
ALTER TABLE product_events ALTER COLUMN id_mismatch SET NOT NULL;

-- DROP CONSTRAINT IF EXISTS then ADD is how a CHECK is made idempotent -- the pattern 002 uses for
-- drafts_kind_check and 005 uses throughout -- and it is also how a later revision of this file
-- can correct the vocabulary instead of being frozen at whatever first reached production. The
-- name is the one PostgreSQL would generate for the inline form, so the two converge.
-- The three values are the three ways a row can arrive: a live webhook delivery, a Backfill read
-- through Readonly_View, or an admin replaying one by hand. Reconciler compares a Backfill row
-- against a webhook row, so the distinction has to survive on the row.
ALTER TABLE product_events DROP CONSTRAINT IF EXISTS product_events_source_check;
ALTER TABLE product_events ADD  CONSTRAINT product_events_source_check
  CHECK (source IN ('webhook','backfill','manual'));

-- R3.2 as a constraint rather than as code. A replayed delivery is absorbed here: the insert in
-- task 5.2 is an ON CONFLICT ... DO NOTHING ... RETURNING id, which returns no row when this index
-- already holds the id, and no row means no dispatch and so no second commission. The exact
-- spelling that insert needs is below, and it is not the obvious one.
--
-- Partial on event_id IS NOT NULL, because every product_events row that predates this feature
-- has event_id NULL and the index must be creatable against live data holding many of them.
--
-- Worth being exact about why, since the obvious reading is wrong in a way that would mislead the
-- next edit: PostgreSQL treats NULLs as *distinct* in a unique index by default, so a plain
-- UNIQUE (event_id) would also accept every historical row -- it is not the case that they would
-- collide with each other. What the predicate buys is three things that do matter:
--   * the index means exactly "the Event_Ids Growth_OS has seen", with no entry per historical
--     row, so it does not carry one dead key for every event ingested before this release;
--   * the intent is stated on the index rather than resting on the default. PostgreSQL 15 added
--     UNIQUE NULLS NOT DISTINCT; under that spelling the historical rows *would* all collide, and
--     a predicate here is what keeps this index correct no matter how the default is written;
--   * it refuses a NULL-id row a *second* time at the index level only when it carries an id,
--     which is the honest statement of the invariant -- an id is unique, an absent id says
--     nothing.
--
-- The cost, and task 5.2 needs this: a partial unique index is not inferred by a bare
-- ON CONFLICT (event_id). PostgreSQL matches an arbiter index only when the statement repeats the
-- predicate, so the insert must read
--   INSERT ... ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING RETURNING id
-- and the form without the WHERE raises "no unique or exclusion constraint matching the ON
-- CONFLICT specification" rather than de-duplicating. A bare ON CONFLICT DO NOTHING with no
-- target still works, since with no target PostgreSQL catches a violation from any index,
-- partial ones included -- but it cannot then be told which index it caught.
CREATE UNIQUE INDEX IF NOT EXISTS uq_product_events_event_id
  ON product_events (event_id) WHERE event_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- Dead-letter store (R3.6)
-- ---------------------------------------------------------------------------------------------
-- Every Event_Ingest rejection *except* a signature failure lands here with the raw payload and
-- the reason, for an admin to read at /admin/reconciliation. A signature failure deliberately does
-- not: a request that fails HMAC verification is unauthenticated, and writing its body to a table
-- an admin reads would turn this table into an unauthenticated write endpoint.
--
-- reason carries no CHECK. The closed vocabulary lives in ingest.py's Rejected, and a copy here
-- would be a second list to keep current -- one that fails *closed*, refusing to record a
-- rejection whose reason this file had not anticipated. Losing the record of a bad payload is
-- worse than storing an unexpected reason string.
CREATE TABLE IF NOT EXISTS ingest_dead_letters (
  id          BIGSERIAL PRIMARY KEY,
  received_at TIMESTAMPTZ DEFAULT now(),
  reason      TEXT NOT NULL,
  event_name  TEXT,                     -- NULL when the body did not parse far enough to carry one
  body        TEXT NOT NULL,            -- the raw payload; ingest.py truncates it to 64 KiB
  resolved_at TIMESTAMPTZ,
  resolved_by BIGINT REFERENCES users(id)
);

-- ---------------------------------------------------------------------------------------------
-- Divergence ledger (R5.4, R5.6)
-- ---------------------------------------------------------------------------------------------
-- One row per differing measure per Reconciler run, carrying the four things R5.4 names: the
-- measure, the SaaS_Platform value, the Growth_OS value and the range examined. range_start and
-- range_end are columns rather than a formatted string in note, because 010's reconciliation_open
-- and the dashboard KPI (R5.5) filter on them.
--
-- The values are NUMERIC(20,4) and nullable so one table can hold measures of different kinds:
-- a count, a minor-unit total, and the delivery-lag observation R5.6 requires -- which is recorded
-- as p50 and max over the examined rows under measure names of its own, with saas_value NULL,
-- because a lag has no SaaS-side counterpart to differ from. NUMERIC rather than BIGINT so a
-- fractional lag or a p50 between two integers is recorded as measured.
--
-- currency is set for the payment_total_{CCY} measures and NULL for the rest. Totals are compared
-- per currency and never summed across them, for the same reason Settlement_Currency exists: the
-- sum of a USD total and an INR total is not a quantity.
--
-- Nothing here is written by Reconciler except INSERT, and Reconciler touches payments, commissions
-- and payouts not at all (R5.7). This table is a report an admin acts on, not an input to a fixer:
-- an automatic corrector that mis-read a currency would rewrite money with no human in the loop.
CREATE TABLE IF NOT EXISTS reconciliation_divergences (
  id           BIGSERIAL PRIMARY KEY,
  observed_at  TIMESTAMPTZ DEFAULT now(),
  measure      TEXT NOT NULL,
  range_start  DATE NOT NULL,
  range_end    DATE NOT NULL,           -- exclusive, matching saaslink.Range
  saas_value   NUMERIC(20,4),
  growth_value NUMERIC(20,4),
  currency     CHAR(3),                 -- set for payment_total_* measures, else NULL
  resolved_at  TIMESTAMPTZ,
  resolved_by  BIGINT REFERENCES users(id),
  note         TEXT
);
