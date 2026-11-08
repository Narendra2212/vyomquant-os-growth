-- v10: the read surfaces. `affiliate_stats` redefined over the minor-unit columns, plus the two
-- views the Creator_Portal and the reconciliation page read.
-- Requirements 5.5, 7.6, 14.2, 14.3, 14.4, 14.5, 22.9.
--
-- Idempotent, under the same constraint every file from 005 records. migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, inside one advisory lock and one transaction, so
-- this file re-executes forever. Every view below is DROP ... CASCADE then CREATE OR REPLACE,
-- which converges on its second and ten-thousandth application (R22.9).
--
-- Why both halves of that pair, when either alone looks sufficient: CREATE OR REPLACE VIEW cannot
-- change a column's name, type or position, so it alone would freeze these definitions at whatever
-- first reached production -- a later revision of this file correcting a type could never be
-- applied. The DROP is what makes the definitions revisable, and it is the same reasoning 005
-- through 009 use for DROP CONSTRAINT IF EXISTS then ADD. OR REPLACE then costs nothing and is the
-- idempotency declaration test_repo_state.py and test_prop_migrations_idempotent.py scan for.
--
-- CASCADE is safe here because 010 sorts last: nothing in app/sql/ can depend on these views. A
-- future 011 that builds on one of them must be read alongside this file, because CASCADE would
-- drop its object on every boot and the CREATE that restores it would never run.

-- =============================================================================================
-- affiliate_stats: the 002 column list exactly, recomputed from the minor-unit columns (R7.6)
-- =============================================================================================
-- THE CONSTRAINT THAT DECIDES THIS SHAPE, and it is not the one the design anticipated.
--
-- The design and task 3.5 both call for `affiliate_stats` to keep its existing column names and
-- *add* `*_minor` siblings. That cannot be done to `affiliate_stats` itself. 002 ends with
--
--   CREATE OR REPLACE VIEW affiliate_stats AS SELECT a.id, ... paid_out_inr FROM affiliates a;
--
-- eleven columns, and 002 re-executes on every startup, before this file, forever. So at the
-- moment 002 runs, `affiliate_stats` holds whatever this file left it holding on the previous
-- boot -- and PostgreSQL refuses to replace a view with one that has fewer columns:
--
--   ERROR:  cannot drop columns from view
--
-- Measured, not assumed: a view of (a, b) accepts a replacement of (a, b, cc) -- appending is
-- allowed -- and then refuses the replacement of (a, b) that would take `cc` away again. A widened
-- `affiliate_stats` would therefore apply cleanly on the boot that widened it and make 002 raise
-- on the *next* boot, which makes migrate.run() raise, which means the application never starts
-- again and cannot be repaired through the application. The first boot would look like a success.
--
-- Nothing in this file can avoid that, because the end state of one boot is the state 002 meets at
-- the start of the next, and 002 cannot be edited (R7.5, and its bytes are pinned in
-- test_repo_state.BASELINE_DIGESTS). The DROP below does not help either: it runs after 002, not
-- before it.
--
-- So the column list here is 002's, exactly -- same eleven names, same types, same order -- and
-- the `*_minor` siblings go on `affiliate_stats_minor` below, which 002 has never heard of and so
-- can never clobber. Every reader keeps reading the name it reads today:
--
--   dashboard.py:64          name, code, clicks, signups, paid_users
--   main.py:367              name, clicks, signups, paid_users          (the weekly report)
--   affiliates.py:141        active_paid_users
--   affiliates.py:301        SELECT *  -> clicks, signups, paid_users, active_paid_users,
--                                        pending_inr, payable_inr, paid_out_inr
--   affiliates.py:339        SELECT *  -> name, code, status, clicks, signups, paid_users,
--                            (/admin/affiliates)  pending_inr, payable_inr
--
-- which is the whole of the eleven, so none of them is spare.
--
-- Types have to match 002's to the typmod, and two of them are easy to get wrong:
--   * the four count columns are bigint, because count(*) is. A sum() cannot replace one --
--     "cannot change data type of view column from bigint to numeric" -- which is why the minor
--     totals are not spelled as counts.
--   * the three money columns are numeric with no typmod, which round(x / 100, 2) also is.
--
-- Dropped and recreated rather than replaced in place: see the file header. It is also why this
-- view is a projection of the next one instead of a copy of its arithmetic -- one definition of
-- each total, so pending_inr cannot drift from pending_minor.
DROP VIEW IF EXISTS affiliate_stats CASCADE;
DROP VIEW IF EXISTS affiliate_stats_minor CASCADE;

-- ---------------------------------------------------------------------------------------------
-- affiliate_stats_minor: the eleven, plus the three `*_minor` siblings
-- ---------------------------------------------------------------------------------------------
-- The relation the design asked `affiliate_stats` to become, under a name 002 does not touch. The
-- eleven legacy columns come first and in 002's order, so `affiliate_stats` below is a literal
-- prefix of this view and inherits its types unchanged.
--
-- The counts are 002's subqueries verbatim, including the 35-day window `active_paid_users` feeds
-- to tier_rate() in affiliates.py. They are counts of rows, not money, so there is no minor-unit
-- question to answer about them and no sibling to add.
--
-- The three totals are the ones R7.6 moves onto the migrated Money_Amount columns:
--
--   pending_minor   commissions.amount_minor, status 'pending'
--   payable_minor   commissions.amount_minor, status 'payable' or 'adjustment', not yet paid out.
--                   'adjustment' belongs in this set and carries a negative amount for a refund
--                   clawback (006), so a clawback reduces what is payable rather than being
--                   invisible until the payout runs.
--   paid_out_minor  payouts.net_minor, status 'paid' -- net, after TDS, which is what the creator
--                   actually received and so what "Paid to you" on the portal means.
--
-- Summing amount_minor across a creator's rows is a single-currency sum and therefore a quantity:
-- commissions.amount_minor is the Settlement_Currency amount by construction (005), the source
-- amount lives in src_amount_minor, and payouts exist only in Settlement_Currency (R6.7). The
-- currency code itself is deliberately not a column here -- Settlement_Currency is configuration
-- (PAYOUT_SETTLEMENT_CURRENCY), not a value on these rows, and a view that reported
-- max(amount_currency) would be guessing from the data which setting produced it. R6.8's label
-- comes from money.py, which reads the setting.
--
-- The inner subquery exists so each sum is written once and both the minor and the rupee column
-- are derived from it. coalesce sits *outside* round() rather than inside the sum: 002 returns a
-- bare 0 for a creator with no commissions and this returns the same 0, where
-- round(0 / 100, 2) would render 0.00 and change every "₹0" on the portal and on
-- /admin/affiliates. sum(bigint) is numeric in PostgreSQL, not bigint, hence the explicit ::bigint
-- on the minor columns -- a minor-unit total is a count of minor units and should read as one.
CREATE OR REPLACE VIEW affiliate_stats_minor AS
SELECT b.id, b.name, b.code, b.status,
       b.clicks, b.signups, b.paid_users, b.active_paid_users,
       coalesce(round(b.pending_sum  / 100, 2), 0) AS pending_inr,
       coalesce(round(b.payable_sum  / 100, 2), 0) AS payable_inr,
       coalesce(round(b.paid_out_sum / 100, 2), 0) AS paid_out_inr,
       coalesce(b.pending_sum,  0)::bigint         AS pending_minor,
       coalesce(b.payable_sum,  0)::bigint         AS payable_minor,
       coalesce(b.paid_out_sum, 0)::bigint         AS paid_out_minor
  FROM (
       SELECT a.id, a.name, a.code, a.status,
              (SELECT count(*) FROM clicks c
                WHERE c.code = a.code AND c.kind = 'affiliate')              AS clicks,
              (SELECT count(*) FROM attributions t
                WHERE t.affiliate_id = a.id AND t.status = 'valid')          AS signups,
              (SELECT count(DISTINCT p.user_email) FROM payments p
                 JOIN attributions t ON t.user_email = p.user_email
                WHERE t.affiliate_id = a.id AND t.status = 'valid'
                  AND p.refunded_at IS NULL)                                 AS paid_users,
              (SELECT count(DISTINCT p.user_email) FROM payments p
                 JOIN attributions t ON t.user_email = p.user_email
                WHERE t.affiliate_id = a.id AND t.status = 'valid'
                  AND p.refunded_at IS NULL
                  AND p.paid_at > now() - interval '35 days')                AS active_paid_users,
              (SELECT sum(k.amount_minor) FROM commissions k
                WHERE k.affiliate_id = a.id
                  AND k.status IN ('pending'))                               AS pending_sum,
              (SELECT sum(k.amount_minor) FROM commissions k
                WHERE k.affiliate_id = a.id
                  AND k.status IN ('payable','adjustment')
                  AND k.payout_id IS NULL)                                   AS payable_sum,
              (SELECT sum(o.net_minor) FROM payouts o
                WHERE o.affiliate_id = a.id AND o.status = 'paid')           AS paid_out_sum
         FROM affiliates a
       ) b;

-- The eleven, in 002's order, so 002's own CREATE OR REPLACE on the next boot is a shape-for-shape
-- swap and succeeds. It replaces this projection with its own arithmetic over amount_inr for the
-- length of one transaction; this file then puts the minor-unit definition back, before anything
-- outside migrate.run() can read either. That is what "010 wins because it sorts after 002" means
-- in practice.
CREATE OR REPLACE VIEW affiliate_stats AS
SELECT id, name, code, status,
       clicks, signups, paid_users, active_paid_users,
       pending_inr, payable_inr, paid_out_inr
  FROM affiliate_stats_minor;

-- =============================================================================================
-- creator_commission_rows: one row per commission (R14.2, R14.3, R14.4, R14.5)
-- =============================================================================================
-- One query per portal panel instead of rows assembled in Python, which is the reason the design
-- puts these joins in a view: scope.py adds `WHERE affiliate_id = %s` and nothing else.
--
-- affiliate_id is a column rather than being reachable only through a join, because R15.3 makes
-- the predicate the isolation mechanism. A panel that had to join its way to the affiliate could
-- be written without the predicate and still return rows.
--
-- Both currencies, as R14.4 requires: src_base_minor / src_amount_minor / src_currency are what
-- the payment was made in, base_minor / amount_minor / amount_currency are the Settlement_Currency
-- figures the payout is computed from, and the four fx_* columns are the Fx_Rate_Record actually
-- applied, copied onto the commission by 005 so the row still explains itself after a rate is
-- corrected. All four are NULL when the two currencies match and src_* mirrors the settlement
-- amount, so the portal shows the FX line for exactly the rows carrying fx_rate IS NOT NULL.
--
-- The legacy rupee columns are deliberately absent. Nothing reads this view yet, so there is no
-- compatibility to keep, and base_inr / amount_inr are only truthful while Settlement_Currency is
-- INR -- exposing them on a new surface would invite a reader that silently breaks the day it is
-- not.
--
-- created_at is the commission date R14.3 names. rate_pct is the rate applied, read from the row
-- rather than recomputed from the amounts, because a clawback and a rate correction both change
-- the amount without changing the rate that was contracted.
--
-- Neither join can multiply a row: payouts.id is its primary key and attributions.user_email is
-- its primary key. Both are LEFT, and each NULL says something true -- payout_id IS NULL means no
-- payout has settled the commission yet, and a missing attributions row means the relationship
-- that produced the commission is not the local attribution record (a User_Referrer commission, or
-- one deferred and resolved later).
--
-- current_plan is the plan on the account's most recent payment that has not been refunded, which
-- is the only "current plan" this database holds: there is no local accounts table, and
-- growth_ro.accounts is on the other side of Readonly_View. The ORDER BY breaks a same-timestamp
-- tie on payment_id so the answer is stable between two reads of an unchanged table rather than
-- whichever row the scan reached first.
--
-- user_email is unmasked, and that is the design's decision rather than an oversight: the same
-- view feeds the admin area, which legitimately shows the full address (R17.6). Masking is
-- mask.py's job and happens in scope.py on the way out (R17.4).
DROP VIEW IF EXISTS creator_commission_rows CASCADE;
CREATE OR REPLACE VIEW creator_commission_rows AS
SELECT k.id              AS commission_id,
       k.affiliate_id,
       k.payment_id,
       k.user_email,
       k.created_at,
       k.rate_pct,
       k.status,
       k.adjustment_reason,
       k.provisional,
       k.src_base_minor,
       k.src_amount_minor,
       k.src_currency,
       k.base_minor,
       k.amount_minor,
       k.amount_currency,
       k.fx_rate,
       k.fx_source,
       k.fx_observed_at,
       k.fx_rate_date,
       k.payout_id,
       o.period          AS payout_period,
       o.status          AS payout_status,
       o.paid_at         AS payout_paid_at,
       t.attributed_at   AS signup_at,
       (SELECT p.plan FROM payments p
         WHERE p.user_email = k.user_email
           AND p.refunded_at IS NULL
         ORDER BY p.paid_at DESC NULLS LAST, p.payment_id DESC
         LIMIT 1)        AS current_plan
  FROM commissions k
  LEFT JOIN payouts      o ON o.id = k.payout_id
  LEFT JOIN attributions t ON t.user_email = k.user_email;

-- =============================================================================================
-- reconciliation_open: unresolved divergences, and the count the dashboard KPI reads (R5.5)
-- =============================================================================================
-- resolved_at IS NULL is the whole definition of "open". 007 keeps resolved rows rather than
-- deleting them, so the ledger stays a history and this view stays the worklist.
--
-- open_count is count(*) OVER (), which puts the total on every row. Measured, because the obvious
-- worry is real and the answer is not obvious: a window function blocks predicate push-down, so
-- `SELECT * FROM reconciliation_open WHERE measure = 'payment_count'` still reports the full open
-- count rather than the count of the filtered rows. That is what makes one view serve both the
-- /admin/reconciliation table and the KPI card beside "Commissions owed".
--
-- The one thing a reader has to know: with no open divergences the view is empty, so there is no
-- row to carry a zero. The KPI reads
--   SELECT coalesce(max(open_count), 0) AS n FROM reconciliation_open
-- which is correct at zero. That suits R5.5 exactly -- the card is required *while* unresolved
-- rows exist -- and a window function is still the right tool, because the alternative of a
-- separate scalar query would let the table and the card disagree between two reads.
--
-- No divergence is computed here. saas_value and growth_value are recorded as Reconciler observed
-- them and the subtraction is left to the reader, because the pair is not always a difference:
-- 007 stores the R5.6 delivery-lag observations in the same table with saas_value NULL, having no
-- SaaS-side counterpart to differ from.
DROP VIEW IF EXISTS reconciliation_open CASCADE;
CREATE OR REPLACE VIEW reconciliation_open AS
SELECT d.id,
       d.observed_at,
       d.measure,
       d.range_start,
       d.range_end,
       d.saas_value,
       d.growth_value,
       d.currency,
       d.note,
       count(*) OVER () AS open_count
  FROM reconciliation_divergences d
 WHERE d.resolved_at IS NULL;
