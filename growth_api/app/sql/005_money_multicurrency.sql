-- v5: Money_Amount representation -- minor-unit integers plus a currency code on every money row.
-- Requirements 6.1, 6.2, 7.1, 7.2, 7.3, 7.4, 7.5, 7.7, 22.9.
--
-- Strictly additive, and that is not a preference. migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, so:
--
--   1. This file re-executes forever. Every backfill below is guarded on its own column being
--      NULL, which is what makes the second and ten-thousandth application a no-op (R7.4).
--   2. No column an earlier file reads can be dropped. 002 ends with
--      CREATE OR REPLACE VIEW affiliate_stats AS ... sum(amount_inr) ... sum(net_inr),
--      so dropping amount_inr, base_inr, gross_inr, tds_inr or net_inr would make 002 fail to
--      execute, which makes migrate.run() raise, which means the application never starts again.
--
-- So the legacy NUMERIC(12,2) columns stay, and stay truthful: the *_minor columns are the
-- authority, and the mirror CHECKs at the bottom tie the two together for INR -- the only
-- currency the legacy columns can express. 010 redefines affiliate_stats over minor units.

-- Rounds half away from zero, for both signs: PostgreSQL's round(numeric) does that, and so does
-- Python's decimal.ROUND_HALF_UP in money.from_major (money.py). The two therefore agree on ties
-- including negative ones -- round(-0.005 * 100) is -1 here and from_major(Decimal("-0.005"))
-- gives -1 there -- which is what lets the Python money path and this migration produce the same
-- integer for the same rupee value (R7.3). Property 10 asserts that agreement against this
-- function directly, so do not substitute a different rounding mode.
-- IMMUTABLE because the result depends on nothing but the argument; STRICT because NULL in is
-- NULL out, which keeps a NULL amount a NULL amount rather than a silent zero.
CREATE OR REPLACE FUNCTION inr_to_minor(v NUMERIC) RETURNS BIGINT
  LANGUAGE sql IMMUTABLE STRICT AS $$ SELECT round(v * 100)::bigint $$;

-- ---------------------------------------------------------------------------------------------
-- Columns
-- ---------------------------------------------------------------------------------------------

ALTER TABLE payments
  ADD COLUMN IF NOT EXISTS amount_minor BIGINT,       -- signed count of minor units
  ADD COLUMN IF NOT EXISTS currency     CHAR(3);      -- ISO 4217; scales amount_minor

ALTER TABLE commissions
  ADD COLUMN IF NOT EXISTS amount_minor     BIGINT,   -- Settlement_Currency; negative for a clawback
  ADD COLUMN IF NOT EXISTS amount_currency  CHAR(3),
  ADD COLUMN IF NOT EXISTS base_minor       BIGINT,   -- Settlement_Currency base
  ADD COLUMN IF NOT EXISTS src_amount_minor BIGINT,   -- source currency; mirrors amount_minor when they match
  ADD COLUMN IF NOT EXISTS src_base_minor   BIGINT,
  ADD COLUMN IF NOT EXISTS src_currency     CHAR(3),
  -- The Fx_Rate_Record actually applied, copied onto the row rather than referenced, so a
  -- commission still explains itself after a rate row is corrected (R6.6, R10.7). All four stay
  -- NULL when the source and settlement currencies match.
  ADD COLUMN IF NOT EXISTS fx_rate          NUMERIC(20,10),
  ADD COLUMN IF NOT EXISTS fx_source        TEXT,
  ADD COLUMN IF NOT EXISTS fx_observed_at   TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS fx_rate_date     DATE;

ALTER TABLE payouts
  ADD COLUMN IF NOT EXISTS gross_minor BIGINT,
  ADD COLUMN IF NOT EXISTS tds_minor   BIGINT,
  ADD COLUMN IF NOT EXISTS net_minor   BIGINT,
  ADD COLUMN IF NOT EXISTS currency    CHAR(3);

-- ---------------------------------------------------------------------------------------------
-- Guarded backfill (R7.2, R7.3, R7.4)
-- ---------------------------------------------------------------------------------------------
-- Every existing row is INR, because INR is all the schema could hold. Each statement is guarded
-- on the column it fills rather than on one column standing in for the group: a column promoted
-- to NOT NULL below needs the preceding statement to have eliminated every NULL in *that* column,
-- and a guard on a sibling could leave one behind and turn the promotion into a startup crash.
-- Totals are conserved exactly (R7.7): the source is NUMERIC(12,2), so v * 100 is already an
-- integer and round() discards nothing -- sum(amount_minor) = sum(amount_inr) * 100, no residue.

UPDATE payments SET amount_minor = inr_to_minor(amount_inr) WHERE amount_minor IS NULL;
UPDATE payments SET currency     = 'INR'                    WHERE currency     IS NULL;

UPDATE commissions
   SET amount_minor     = inr_to_minor(amount_inr),
       base_minor       = inr_to_minor(base_inr),
       src_amount_minor = inr_to_minor(amount_inr),
       src_base_minor   = inr_to_minor(base_inr)
 WHERE amount_minor IS NULL;
UPDATE commissions SET amount_currency = 'INR' WHERE amount_currency IS NULL;
UPDATE commissions SET src_currency    = 'INR' WHERE src_currency    IS NULL;

UPDATE payouts
   SET gross_minor = inr_to_minor(gross_inr),
       tds_minor   = inr_to_minor(tds_inr),
       net_minor   = inr_to_minor(net_inr)
 WHERE gross_minor IS NULL;
UPDATE payouts SET currency = 'INR' WHERE currency IS NULL;

-- ---------------------------------------------------------------------------------------------
-- NOT NULL promotions, each after the backfill that makes it safe
-- ---------------------------------------------------------------------------------------------
-- Only the currency columns are promoted here, and each gets DEFAULT 'INR' first. The default is
-- what makes the promotion safe for a writer that predates this file: on_payment, on_refund and
-- run_payouts in affiliates.py insert into payments, commissions and payouts naming only the
-- NUMERIC columns, and those inserts are live until tasks 7.1, 7.2 and 13 rewrite them. A
-- NOT NULL column with no usable default would make every one of them raise -- the application
-- would start and then fail on every payment, which is a worse outcome than the startup crash
-- case 2 above describes, because it is quieter.
--
-- The *_minor amount columns therefore stay nullable in this file. There is no constant default
-- for an amount: DEFAULT 0 would silently book a payment as free, and a derived default is not
-- something PostgreSQL offers. They are promoted in the migration that lands alongside the
-- rewritten writers, once every insert supplies them. Until then the mirror CHECKs below are
-- inert for a legacy row (a NULL comparison is NULL, not false, so the row passes) and bite on
-- every row the new money path writes.
--
-- SET DEFAULT and SET NOT NULL are their own statements rather than clauses of ADD COLUMN above,
-- because ADD COLUMN IF NOT EXISTS is skipped once the column exists: as separate statements they
-- converge on a database where an earlier revision of this file already added the column bare.

ALTER TABLE payments ALTER COLUMN currency SET DEFAULT 'INR';
ALTER TABLE payments ALTER COLUMN currency SET NOT NULL;

ALTER TABLE commissions ALTER COLUMN amount_currency SET DEFAULT 'INR';
ALTER TABLE commissions ALTER COLUMN amount_currency SET NOT NULL;
ALTER TABLE commissions ALTER COLUMN src_currency    SET DEFAULT 'INR';
ALTER TABLE commissions ALTER COLUMN src_currency    SET NOT NULL;

ALTER TABLE payouts ALTER COLUMN currency SET DEFAULT 'INR';
ALTER TABLE payouts ALTER COLUMN currency SET NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- Currency CHECKs and the legacy-column mirrors
-- ---------------------------------------------------------------------------------------------
-- DROP CONSTRAINT IF EXISTS then ADD is how a CHECK is made idempotent -- the pattern 002 already
-- uses for drafts_kind_check -- and it is also how the predicate can be corrected by a later
-- revision of this file instead of being frozen at whatever first reached production.

-- R6.3's last line of defence. money.parse_currency rejects a code outside the ISO 4217 table and
-- Event_Ingest rejects one outside it too, but a backfill, a psql session or a future code path
-- reaches these columns without passing either. Shape only: the table of valid codes lives in
-- money.py, and duplicating it here would be a second copy to keep current.
-- CHAR(3) pads a short value with blanks, and the cast to text for the match strips them, so 'IN'
-- fails this check rather than passing as 'IN '.
ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_currency_check;
ALTER TABLE payments ADD  CONSTRAINT payments_currency_check
  CHECK (currency ~ '^[A-Z]{3}$');

ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_currency_check;
ALTER TABLE commissions ADD  CONSTRAINT commissions_currency_check
  CHECK (amount_currency ~ '^[A-Z]{3}$' AND src_currency ~ '^[A-Z]{3}$');

ALTER TABLE payouts DROP CONSTRAINT IF EXISTS payouts_currency_check;
ALTER TABLE payouts ADD  CONSTRAINT payouts_currency_check
  CHECK (currency ~ '^[A-Z]{3}$');

-- A stored rate of zero produces a zero commission and a negative one inverts it. fx_rates in 009
-- refuses both at the source; this refuses them on the copy, because copies drift.
ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_fx_rate_check;
ALTER TABLE commissions ADD  CONSTRAINT commissions_fx_rate_check
  CHECK (fx_rate IS NULL OR fx_rate > 0);

-- The compatibility mirrors. amount_inr, base_inr, gross_inr, tds_inr and net_inr are retained
-- for 002's affiliate_stats, dashboard.py and the weekly report in main.py, and these CHECKs are
-- what stop them drifting from the authority while they are still read. Each is conditional on
-- the row being INR, since that is the only currency a NUMERIC rupee column can state: a USD
-- commission leaves the legacy column holding the settlement amount and the condition false.
ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_currency_mirror;
ALTER TABLE payments ADD  CONSTRAINT payments_currency_mirror
  CHECK (currency <> 'INR' OR amount_inr = amount_minor::numeric / 100);

ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_currency_mirror;
ALTER TABLE commissions ADD  CONSTRAINT commissions_currency_mirror
  CHECK (amount_currency <> 'INR' OR amount_inr = amount_minor::numeric / 100);

ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_base_mirror;
ALTER TABLE commissions ADD  CONSTRAINT commissions_base_mirror
  CHECK (amount_currency <> 'INR' OR base_inr = base_minor::numeric / 100);

ALTER TABLE payouts DROP CONSTRAINT IF EXISTS payouts_currency_mirror;
ALTER TABLE payouts ADD  CONSTRAINT payouts_currency_mirror
  CHECK (currency <> 'INR'
         OR (gross_inr = gross_minor::numeric / 100
             AND tds_inr = tds_minor::numeric / 100
             AND net_inr = net_minor::numeric / 100));
