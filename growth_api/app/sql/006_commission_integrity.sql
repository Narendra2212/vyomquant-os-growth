-- v6: commission integrity -- one live commission per payment, and one adjustment per payment
-- per reason. Requirements 3.3, 3.4, 3.5, 9.5, 10.3, 11.2, 11.3, 22.9.
--
-- Idempotent, for the same reason 005 is: migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, so this file re-executes forever. Every
-- statement below is either IF NOT EXISTS, CREATE TABLE IF NOT EXISTS, or the
-- DROP CONSTRAINT IF EXISTS then ADD pair that 002 uses for drafts_kind_check.
--
-- Additive on columns. Nothing here drops a column: 002 ends with
--   CREATE OR REPLACE VIEW affiliate_stats AS ... sum(amount_inr) ...
-- and recreates that view on every boot, so dropping amount_inr would make migrate.run() raise
-- on every startup from then on. The *constraint* dropped below is not read by any view.

-- ---------------------------------------------------------------------------------------------
-- The constraint that has to go
-- ---------------------------------------------------------------------------------------------
-- 002_affiliates_referrals_launch.sql:76 declares UNIQUE (payment_id, status) on commissions, and
-- 'adjustment' is one of the five statuses commissions_status_check admits. That constraint is
-- wrong in both directions:
--
--   1. Too permissive for the live set. One row per *status* means a single payment can carry a
--      'pending', a 'payable' AND a 'paid' commission at the same time -- three simultaneous
--      claims on the same revenue. uq_commissions_live_payment below is the invariant that was
--      meant (R10.3, R3.3).
--   2. Too restrictive for the correction set, which is the money defect. It admits exactly one
--      'adjustment' row per payment regardless of reason. A payment can need two: a refund
--      clawback (R11.2) and a rate correction after a link confirmation (R9.5), when a
--      provisional commission is recomputed and the payment is refunded a month later. With the
--      composite constraint in place the second insert collides -- and because on_refund inserts
--      with ON CONFLICT DO NOTHING, the collision is swallowed and the row is SILENTLY DROPPED.
--      The creator keeps money the business refunded and nothing errors anywhere. Today the
--      defect is latent because refunds are the only producer of adjustment rows; R9.5 rate
--      corrections make it live.
--
-- So it is dropped rather than kept alongside the two partial indexes: keeping it would preserve
-- defect 2 untouched, since a constraint cannot be narrowed by adding another one next to it.
--
-- Dropping it is safe under replay. 002's CREATE TABLE IF NOT EXISTS does not re-add an inline
-- constraint to an existing table, so the drop is a no-op from the second startup onward; on a
-- fresh database 002 creates the constraint and this file drops it inside the same transaction.
-- ON CONFLICT DO NOTHING keeps working for callers: with no conflict target named, PostgreSQL
-- catches a unique violation from any index, partial ones included.
ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_payment_id_status_key;

-- ---------------------------------------------------------------------------------------------
-- Columns
-- ---------------------------------------------------------------------------------------------
ALTER TABLE commissions
  -- Why the reason is a column rather than being folded into status: the two adjustment kinds
  -- are distinguishable only by reason, and uq_commissions_adjustment keys on it.
  ADD COLUMN IF NOT EXISTS adjustment_reason TEXT,
  -- Set while the referrer sits in Unmatched_Queue and the commission was computed at the
  -- User_Referrer rate (R9.5). Cleared when a confirmed link turns it into a Creator_Referrer
  -- commission and a 'rate_correction' adjustment carries the difference.
  ADD COLUMN IF NOT EXISTS provisional       BOOLEAN NOT NULL DEFAULT false;

-- ADD COLUMN IF NOT EXISTS is skipped entirely once the column exists, so the DEFAULT and the
-- NOT NULL above never reach a database where an earlier revision of this file added `provisional`
-- bare. As separate statements they converge on that database too -- the same reason 005 promotes
-- its currency columns outside the ADD COLUMN clause. Order matters: fill, then default, then
-- NOT NULL, because the promotion fails if a single NULL is left.
UPDATE commissions SET provisional = false WHERE provisional IS NULL;
ALTER TABLE commissions ALTER COLUMN provisional SET DEFAULT false;
ALTER TABLE commissions ALTER COLUMN provisional SET NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- Backfill, before the CHECK that would otherwise refuse the existing rows
-- ---------------------------------------------------------------------------------------------
-- commissions_adjustment_reason_check requires every 'adjustment' row to carry a reason, and
-- ADD CONSTRAINT validates existing rows immediately. Rows written before this file have
-- adjustment_reason NULL by construction, so without this statement the ADD below raises on any
-- deployment that has ever refunded a paid commission -- and it would raise again on every
-- subsequent startup, which is the permanent-startup-failure case.
--
-- 'refund_clawback' is the truthful value, not a convenient one: on_refund's negated insert in
-- affiliates.py is the only code path that has ever produced an 'adjustment' row, so every
-- pre-existing one is a refund clawback. A constant backfill also cannot collide in
-- uq_commissions_adjustment, because the constraint dropped above already held these rows to at
-- most one adjustment per payment.
--
-- Guarded on the column it fills, which is what makes the second application a no-op.
UPDATE commissions
   SET adjustment_reason = 'refund_clawback'
 WHERE status = 'adjustment' AND adjustment_reason IS NULL;

-- ---------------------------------------------------------------------------------------------
-- The reason vocabulary
-- ---------------------------------------------------------------------------------------------
-- A biconditional, so it bites in both directions: an 'adjustment' row cannot omit its reason,
-- and a non-adjustment row cannot carry one. The second half matters as much as the first -- a
-- reason on a 'pending' row would put it outside uq_commissions_adjustment's predicate while
-- looking like a correction to anything reading the column.
--
-- The NULL-tolerant second clause is not redundant with the first: it is what pins the vocabulary
-- to the two reasons the design names, so a typo ('rate-correction', 'refund') is refused at write
-- time rather than silently creating a third adjustment class that neither partial index groups.
--
-- NOTE for task 7.2: on_refund currently inserts status='adjustment' naming no reason, so this
-- CHECK refuses that insert until it is rewritten to set adjustment_reason='refund_clawback'.
-- That is the intended coupling -- the insert has to name a reason to land in the right partial
-- index -- and a CHECK violation is not swallowed by ON CONFLICT DO NOTHING, so the failure is
-- loud rather than another silently dropped row.
ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_adjustment_reason_check;
ALTER TABLE commissions ADD  CONSTRAINT commissions_adjustment_reason_check
  CHECK ( (status = 'adjustment') = (adjustment_reason IS NOT NULL)
          AND (adjustment_reason IS NULL
               OR adjustment_reason IN ('refund_clawback','rate_correction')) );

-- ---------------------------------------------------------------------------------------------
-- The two partial unique indexes that replace the composite constraint
-- ---------------------------------------------------------------------------------------------
-- They partition the status space, which is why they can coexist:
--
--   'pending' | 'payable' | 'paid'  -> the live set: one row per payment
--   'adjustment'                    -> the correction set: one row per payment per reason
--   'clawed_back'                   -> neither, and correctly so: on_refund only ever UPDATEs a
--                                      row into that status and never inserts one, so no
--                                      duplicate can arise there.
--
-- Every legal transition keeps at most one row inside the live predicate: pending -> payable ->
-- paid moves a single row through it, and pending -> clawed_back removes it.
--
-- An adjustment carries status='adjustment', which is outside the live predicate, so the negated
-- row R11.2 requires is insertable while the 'paid' row it corrects still exists. That is
-- required, not incidental: the 'paid' row must survive as the record of what was actually paid,
-- and the adjustment is a separate row that deducts from the next payout.
--
-- R10.3, R3.3: at most one live commission per payment.
CREATE UNIQUE INDEX IF NOT EXISTS uq_commissions_live_payment
  ON commissions (payment_id)
  WHERE status IN ('pending','payable','paid');

-- R11.3, R9.5: at most one adjustment per payment per reason, so a refund clawback and a rate
-- correction on the same payment occupy different index entries instead of colliding.
-- adjustment_reason is NOT NULL for every row this index covers, enforced by the CHECK above --
-- which is what keeps the key from degenerating: two NULL reasons would not compare equal in a
-- btree, so NULL-reason adjustment rows would both be admitted and the defect would be back.
CREATE UNIQUE INDEX IF NOT EXISTS uq_commissions_adjustment
  ON commissions (payment_id, adjustment_reason)
  WHERE status = 'adjustment';

-- If uq_commissions_live_payment ever fails to create, the cause is defect 1 above having already
-- happened: two rows for one payment in two different live statuses. No shipped code path creates
-- that (on_payment inserts 'pending' once per payment and returns early on a repeat; run_payouts
-- and on_refund only UPDATE status), so it cannot arise from history -- it is the prospective hole
-- the index closes. The PostgreSQL error names the duplicated payment_id; resolving which of the
-- rows is the real claim is a decision about what a creator is owed, so it belongs to a human and
-- is deliberately not automated here.

-- ---------------------------------------------------------------------------------------------
-- Deferral queues (R3.4, R3.5)
-- ---------------------------------------------------------------------------------------------
-- Both are keyed on payment_id rather than carrying a surrogate key, so a redelivered late event
-- neither inserts a second row nor updates anything. The deferral inherits the idempotency of the
-- commission it stands in for.
--
-- Neither references payments(payment_id), and that is the point of them: a deferral exists
-- precisely when the payment side of the story is incomplete. deferred_refunds holds a refund for
-- a payment that has not arrived yet (R11.6), so a foreign key would refuse exactly the row the
-- table is for -- and refusing it is how an event gets dropped.

-- A payment that could not produce a commission yet. Retried by the hourly sweep in task 7.3;
-- `attempts` and `last_error` are what let a deferral past COMMISSION_RETRY_LIMIT stop being
-- retried and be listed for admin review instead of abandoned silently.
CREATE TABLE IF NOT EXISTS deferred_commissions (
  payment_id  TEXT PRIMARY KEY,
  user_email  TEXT NOT NULL,
  -- 'no_relationship': no referral relationship for the paying account yet, resolved by a later
  -- referral_linked event. 'fx_unavailable': no Fx_Rate_Record for the payment's currency and
  -- date, retried hourly -- never guessed, because a guessed rate is a wrong commission.
  reason      TEXT NOT NULL CONSTRAINT deferred_commissions_reason_check
              CHECK (reason IN ('no_relationship','fx_unavailable')),
  attempts    INTEGER NOT NULL DEFAULT 0,
  last_error  TEXT,
  created_at  TIMESTAMPTZ DEFAULT now(),
  resolved_at TIMESTAMPTZ
);

-- A refund for a payment Growth_OS has not seen. Applied when the payment arrives, which is what
-- stops an out-of-order refund from leaving a commission standing.
CREATE TABLE IF NOT EXISTS deferred_refunds (
  payment_id  TEXT PRIMARY KEY,
  refunded_at TIMESTAMPTZ NOT NULL,
  created_at  TIMESTAMPTZ DEFAULT now(),
  applied_at  TIMESTAMPTZ
);
