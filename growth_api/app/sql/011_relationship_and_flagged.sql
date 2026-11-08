-- v11: the SaaS relationship record on `attributions`, and `flagged` as a live commission status.
-- Requirements 8.1, 10.3, 10.4, 10.6, 13.1, 13.2, 13.7, 22.9.
--
-- Two things task 7.1 cannot be written without, and neither of them existed after 003-010.
--
--   1. R13.1 and R13.2 make the SaaS_Platform relationship record the sole basis for commission
--      eligibility, and the reconciliation table in the design names the Growth_OS side of
--      `relationship_count` as "`attributions` sourced from a relationship". No earlier file adds
--      a relationship to `attributions`: after 010 the table is `user_email`, `kind`,
--      `affiliate_id`, `referrer_email`, `code`, `click_id`, `utm_content`, `status`,
--      `flag_reason`, `attributed_at` -- nothing carrying a SaaS account identifier, the
--      relationship's creation timestamp, or the marker that separates a relationship-sourced row
--      from a click-sourced one. So `on_payment` had nothing to read and
--      `linking.record_relationship` (task 9.1) had nothing to write.
--   2. R10.4 requires a commission with status `flagged`. 002's `commissions_status_check` admits
--      five statuses and no later file widens it, so that insert raised.
--
-- `attributions` is the home for the relationship rather than a new table, and the reason is that
-- there is deliberately no local accounts table in Growth_OS: the design reconciles `account_count`
-- against `distinct product_events.user_email with signed_up`, so the only join key `on_payment`
-- holds for the paying account is the email address. `attributions` is already keyed on
-- `user_email`, one row per referred user, never overwritten -- which is exactly the shape of
-- "who earns on this account". The `referral_linked` envelope carries the referred user's address
-- as its top-level `email`, which is what lets `record_relationship` write that key.
--
-- Idempotent, under the constraint every file from 005 records. migrate.py runs
--   for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())
-- unconditionally on every application startup, inside one advisory lock and one transaction, so
-- this file re-executes forever and a statement that fails on its second application is a
-- PERMANENT startup failure that cannot be repaired through the application. Every statement below
-- is ADD COLUMN IF NOT EXISTS, CREATE INDEX IF NOT EXISTS, a DROP CONSTRAINT IF EXISTS then ADD
-- pair (002's pattern for drafts_kind_check), an UPDATE guarded on the column it fills, or the
-- DROP INDEX then CREATE UNIQUE INDEX pair the index section below justifies.
--
-- Strictly additive on columns, for the reason 005 and 008 give: 002 ends with
-- CREATE OR REPLACE VIEW affiliate_stats and 010 rebuilds four views, all on every boot, so
-- dropping a column either of them reads would make migrate.run() raise for ever. Nothing here
-- drops a column. 010 is also why this file creates no view: 010 sorts before 011 and drops its
-- views CASCADE on every boot, so an object of this file's that depended on one would be dropped
-- on the next boot and never rebuilt.

-- ---------------------------------------------------------------------------------------------
-- attributions: the relationship record (R8.1, R13.1, R13.2)
-- ---------------------------------------------------------------------------------------------
-- The columns go on bare and the DEFAULT, the NOT NULL and the CHECK follow as their own
-- statements. That is 005's and 008's house style and it is not decoration: ADD COLUMN IF NOT
-- EXISTS is skipped entirely once the column exists, so anything written as a clause of it can
-- never be corrected on a database that already ran an earlier revision of this file.

ALTER TABLE attributions
  -- The referrer's SaaS_Platform account identifier: the key classification is done on. R8.2 and
  -- R8.3 look it up in `link_registry`, which keys on `account_id` and not on an email address,
  -- and R10.6 compares it against the payer. Nullable, because a click-sourced row has no SaaS
  -- identifier for anybody -- `attribute_signup` only ever saw a code and an email.
  ADD COLUMN IF NOT EXISTS referrer_account_id     TEXT,
  -- The referred (paying) account's SaaS_Platform identifier. Recorded beside `user_email` rather
  -- than instead of it: the email is the join key every Growth_OS reader has, and the account id
  -- is what the Reconciler compares against `growth_ro.referral_relationships`.
  ADD COLUMN IF NOT EXISTS referred_account_id     TEXT,
  -- The relationship's creation timestamp, straight from `referral_relationships.created_at`.
  -- This is the value R3.5 and R10.4 both turn on: a relationship created before the account's
  -- first non-refunded payment earns normally, one created after it earns with status `flagged`.
  -- It is emphatically not `attributed_at`, which is when Growth_OS heard about the relationship.
  ADD COLUMN IF NOT EXISTS relationship_created_at TIMESTAMPTZ,
  -- The marker. 'click'        -> written by attribute_signup from a /r/{code} visit: analytics
  --                               labelling only, and commission-bearing for nobody (R13.4, R13.7).
  --             'relationship' -> written by linking.record_relationship from a `referral_linked`
  --                               event or the Backfill: the authoritative record of who earns
  --                               (R13.1), and the set the Reconciler counts for
  --                               `relationship_count`.
  -- A separate column from `kind`, which answers a different question entirely -- 'affiliate' vs
  -- 'referral' is *which programme pays*, this is *where the row came from*.
  ADD COLUMN IF NOT EXISTS source                  TEXT;

-- DEFAULT, then fill, then NOT NULL -- the order 008 uses for affiliates.kind, and the order
-- matters: the promotion fails if a single NULL is left, and separate statements converge on a
-- database where an earlier revision of this file added the column bare.
--
-- 'click' is the truthful default and not a convenient one. `attribute_signup` is the only writer
-- `attributions` has ever had, and it writes one row per signup from a `/r/{code}` click, so every
-- pre-existing row is click-sourced by construction. It is also the right default going forward:
-- `attribute_signup` keeps writing those rows for analytics (R13.3, R13.4) and keeps not naming
-- this column, while `record_relationship` has to name it to claim the commission-bearing set.
ALTER TABLE attributions ALTER COLUMN source SET DEFAULT 'click';
UPDATE attributions SET source = 'click' WHERE source IS NULL;
ALTER TABLE attributions ALTER COLUMN source SET NOT NULL;

ALTER TABLE attributions DROP CONSTRAINT IF EXISTS attributions_source_check;
ALTER TABLE attributions ADD  CONSTRAINT attributions_source_check
  CHECK (source IN ('click','relationship'));

-- A relationship with no creation timestamp cannot be placed relative to the first payment, so
-- R10.4 could not be decided for it and `on_payment` would have to guess which side of the line it
-- fell on. R2.6 makes `relationship_created_at` a required field on `referral_linked`, so the
-- value is always available to the writer; this is what stops a future writer from omitting it and
-- turning an undecidable row into a silently unflagged commission. One direction only: a
-- click-sourced row is free to carry NULL, which is every row that exists today.
ALTER TABLE attributions DROP CONSTRAINT IF EXISTS attributions_relationship_check;
ALTER TABLE attributions ADD  CONSTRAINT attributions_relationship_check
  CHECK (source <> 'relationship' OR relationship_created_at IS NOT NULL);

-- Partial on IS NOT NULL, so the pre-feature rows -- which are all NULL in both columns -- do not
-- all land in one index. `referrer_account_id` is read by classification (R8.2) and by the
-- Unmatched_Queue listing (R9.7); `referred_account_id` is the Reconciler's join back to
-- `growth_ro.referral_relationships` (R5.3).
--
-- Neither is UNIQUE, deliberately. "One referrer per referred account" is already implied by
-- `attributions`' primary key on `user_email`, and a unique index on `referred_account_id` would
-- additionally refuse two email addresses claiming one SaaS account -- a real conflict, but one
-- whose resolution is a decision about who gets paid, so it belongs to a human and to
-- `record_relationship` (task 9.1) rather than to a write that raises on the ingest path.
CREATE INDEX IF NOT EXISTS idx_attributions_referrer_account
  ON attributions (referrer_account_id) WHERE referrer_account_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_attributions_referred_account
  ON attributions (referred_account_id) WHERE referred_account_id IS NOT NULL;

-- The Reconciler's `relationship_count` measure: the relationship-sourced rows whose creation
-- timestamp falls in a bounded date range (R5.3). Partial on the marker, so the index is the
-- commission-bearing set and the click rows stay out of it.
CREATE INDEX IF NOT EXISTS idx_attributions_relationship
  ON attributions (relationship_created_at) WHERE source = 'relationship';

-- ---------------------------------------------------------------------------------------------
-- commissions: `flagged` becomes a legal status (R10.4)
-- ---------------------------------------------------------------------------------------------
-- 002 declares the CHECK inline over five statuses. DROP then ADD converges: on a fresh database
-- 002 creates the five-value constraint and this file replaces it in the same transaction, and on
-- an existing one 002's CREATE TABLE IF NOT EXISTS re-adds nothing, so the replacement stands.
--
-- `flagged` is a *live* claim awaiting a human decision, not a terminal state like `clawed_back`.
-- R10.4's case is a payment whose relationship was recorded after the account's first non-refunded
-- payment: the money is owed under some reading of the relationship and not under another, so the
-- design records the commission and surfaces it rather than dropping it or deferring it.
ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_status_check;
ALTER TABLE commissions ADD  CONSTRAINT commissions_status_check
  CHECK (status IN ('pending','payable','paid','clawed_back','adjustment','flagged'));

-- ---------------------------------------------------------------------------------------------
-- ...and joins the live set, which is the half that actually matters
-- ---------------------------------------------------------------------------------------------
-- Widening the CHECK alone would reopen the defect 006 was written to close. 006 builds
--
--   CREATE UNIQUE INDEX uq_commissions_live_payment ON commissions (payment_id)
--     WHERE status IN ('pending','payable','paid');
--
-- as the statement of R10.3 and R3.3: at most one commission per payment across the live
-- statuses. A `flagged` row sits OUTSIDE that predicate, so one payment could carry a `flagged`
-- row and a `pending` row at the same time -- two simultaneous claims on the same revenue, which
-- is precisely the shape of the defect 006 exists to prevent and the one SaaS migration
-- `024_remediate_referral_double_commission.sql` records as having actually happened once.
--
-- So the predicate is widened to match the CHECK. `flagged` is inside the live set because a
-- flagged commission is a claim that can still be paid -- an admin resolving it moves the row to
-- `pending`, which keeps exactly one row inside the predicate at every step, like every other
-- legal transition. `clawed_back` stays outside it for 006's reason: nothing ever INSERTs that
-- status, so no duplicate can arise there.
--
-- DROP then CREATE rather than a second index under a new name, because 006 runs before this file
-- on every boot and re-creates its own index under the old predicate whenever it is absent. A
-- differently-named index would therefore leave both predicates installed for ever, and the narrow
-- one would keep admitting the flagged-plus-pending pair. Dropping and recreating the same name
-- converges instead: 006's CREATE ... IF NOT EXISTS finds the widened index already present and
-- skips, and this file rebuilds it to the same definition. The cost is one index rebuild per boot
-- on a small table, which is the same price 010 already pays to rebuild four views.
--
-- The invariant is never absent from a concurrent writer's point of view: DROP INDEX takes an
-- ACCESS EXCLUSIVE lock on `commissions` for the rest of the migration transaction, so a
-- concurrent INSERT waits rather than slipping through the gap.
--
-- IF EXISTS on the drop, because the index is absent on the very first boot until 006 creates it;
-- IF NOT EXISTS on the create, which is also the marker `test_repo_state.py` and
-- `test_prop_migrations_idempotent.py` scan this file for.
DROP INDEX IF EXISTS uq_commissions_live_payment;
CREATE UNIQUE INDEX IF NOT EXISTS uq_commissions_live_payment
  ON commissions (payment_id)
  WHERE status IN ('pending','payable','paid','flagged');

-- Nothing is done to `010_views.sql`, and that is a decision rather than an omission.
-- `affiliate_stats_minor` totals `pending_minor` over status 'pending' and `payable_minor` over
-- 'payable' and 'adjustment', so a `flagged` commission appears in neither creator-facing total,
-- and `dashboard.py`'s `commissions_owed` excludes it for the same reason. That is correct: a
-- claim under review is not money the creator is owed yet, and showing it as "Pending" or "Ready
-- for payout" on the portal would promise money that review may withdraw. R10.4 puts a flagged
-- commission on an *admin* review surface, which reads `status = 'flagged'` directly.
