# Implementation Plan: saas-data-integration

## Overview

The plan follows the ordering constraint recorded in the design's "Deliverables by repository"
section. Growth_OS-only work lands first — money representation, commission integrity indexes,
portal, masking, token lifecycle and the registry change have no cross-repository dependency.
Event_Ingest accepts the new vocabulary **before** the SaaS triggers are installed, because a
trigger firing into an ingest that does not know the event name produces a 422 and a dead-letter row
instead of an event. The read-only path comes last.

Two facts shape almost every schema task and are treated as established:

- `migrate.run()` executes **every** file in `growth_api/app/sql/` in sorted order on **every**
  startup (`for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())`, unconditionally,
  inside an advisory lock). A destructive migration breaks startup permanently, and `002` recreates
  `affiliate_stats` over `commissions.amount_inr` and `payouts.net_inr` on every boot. The money
  migration is therefore strictly additive and keeps `amount_inr` as a CHECK-tied mirror.
- `UNIQUE (payment_id, status)` at `growth_api/app/sql/002_affiliates_referrals_launch.sql:76`
  permits one row per status, with `'adjustment'` in the allowed set — so it admits exactly one
  adjustment per payment regardless of reason, and `ON CONFLICT DO NOTHING` in the refund path makes
  a blocked second adjustment fail silently. Today only refunds create adjustments; R9.5 rate
  corrections make the defect live. Tasks 3.1 adds `adjustment_reason` and replaces the constraint
  with two partial unique indexes.

Tasks prefixed **[SaaS repo]** are landed in `github.com/Narendra2212/vyomquant-saas`, **not** in
this repository. A current clone sits at `C:\Users\aa\AppData\Local\Temp\vqsaas` for reading
existing patterns; `047_tenant01_restricted_payment_methods_role.sql` is the precedent for the role
migration.

Baseline: the suite stands at **304 passing plus 1 xfailed** and must still pass at the end. A full
run takes roughly **20 minutes** against PostgreSQL.

## Tasks

- [x] 1. Pre-flight: unblock the registry edit, the secret-detail path and the migration guards
  - [x] 1.1 Widen the `safe.py` name gate and redaction set
    - In `growth_api/app/safe.py`, change `_permitted_names()` to return the union of
      `registry.declared_env_names()` and a new `DECLARED_FIRST_PARTY_ENVS` tuple holding
      `SAAS_READONLY_DSN`, `FX_RATE_BASE_URL`, `FX_RATE_API_KEY`, `PAYOUT_SETTLEMENT_CURRENCY`,
      `REF_USER_RATE_PCT`, `SENTRY_ORG_SLUG`
    - Without this, `safe_detail(Reason.NOT_CONFIGURED, check_vars=["SAAS_READONLY_DSN"])` raises
      `UnsafeDetail`, because `_check_var` admits only registry-declared names once the registry is
      non-empty — and it is non-empty now. Every component added below that tells an operator which
      variable to set would crash on the unhappy path
    - Add `SAAS_READONLY_DSN`, `FX_RATE_API_KEY`, `PAYOUT_SETTLEMENT_CURRENCY` and
      `REF_USER_RATE_PCT` to `FIRST_PARTY_SECRET_ENVS`, with the comment recording that the last two
      are not secrets and sit below `_MIN_REDACTABLE = 6` at their real values
    - _Requirements: 20.7, 22.2, 22.3_

  - [x] 1.2 Replace the hardcoded connector counts in `integrations.py`
    - `integrations_page` holds the literal `"Seven connector slots"` and the two f-string literals
      `{payload["configured"]}/7` and `{payload["connected"]}/7`. Once Sentry joins the connector
      set these render `8/7`. Not a test failure — a silently wrong page
    - Replace all three with `len(CONNECTORS)`
    - _Requirements: 20.2_

  - [x] 1.3 Rewrite the three migration-baseline assertions that this feature invalidates
    - `tests/test_repo_state.py::TestDeploymentBoundary::test_no_migration_numbered_005_or_higher`
      asserts the SQL files are exactly 001-004. Replace it with "every file is numbered and
      idempotent, and 001-004 are unedited", keeping the digest check on the four baseline files
    - `tests/test_prop_migrations_idempotent.py::test_the_baseline_set_is_unchanged` asserts
      `applied_files() == BASELINE`. Make it a subset check on the 001-004 prefix
    - Delete `tests/test_prop_migrations_idempotent.py::test_this_feature_adds_no_migration`. The
      file's own docstring says the generator "becomes real the moment a 005 file appears"; this is
      that moment, and `test_any_new_migration_declares_itself_idempotent` starts doing real work
    - _Requirements: 7.1, 7.5, 22.8, 22.9_

  - [ ]* 1.4 Unit-test the widened name gate
    - Assert `safe_detail` renders each `DECLARED_FIRST_PARTY_ENVS` name without raising, and that a
      name in neither set still raises `UnsafeDetail`
    - _Requirements: 22.2_

- [ ] 2. Money_Amount representation and the additive money migration
  - [x] 2.1 Create `growth_api/app/money.py`
    - `Money(minor: int, currency: str)` frozen slots dataclass; `EXPONENTS` holding the ISO 4217
      decimal exponents (INR 2, USD 2, JPY 0, BHD 3 and the rest of the table); `SYMBOLS` for
      display only
    - `parse_currency`, `from_major`, `to_major`, `format_money`, `parse_money`, `display`,
      `percent_of`, `convert`
    - `format_money` emits `"1,234.56 INR"` — the amount at the recorded currency's exponent, with
      thousands grouping and the code as a suffix. `parse_money` strips grouping, reads the trailing
      code, and recovers `minor` from that code's exponent, so the round trip holds for `"1234 JPY"`,
      `"1.234 BHD"` and `"-1,234.56 INR"` with no special case. `parse_money` tolerates a leading
      symbol but only `format_money` output is guaranteed to round-trip
    - `percent_of` and `convert` each round half-up away from zero, matching the existing `money()`
      helper in `affiliates.py` and PostgreSQL's `round(numeric)`. Order is fixed as
      **rate-then-convert**
    - `parse_money` raises on text it cannot parse; it never returns zero
    - Standard library only — this module imports nothing from the app
    - _Requirements: 6.1, 6.3, 6.4, 6.5, 6.8_

  - [x] 2.2 Create the shared money strategy module
    - `tests/money_strategies.py` with a `money()` strategy covering zero, negatives, the signed
      64-bit bounds and all four exponent classes. The exponent classes are what make the round-trip
      property real rather than an INR-only test
    - _Requirements: 6.5_

  - [x] 2.3 Write the money text property test
    - **Property 8: Money text round-trips, and renders at the recorded exponent**
    - **Validates: Requirements 6.4, 6.5, 6.8**

  - [x] 2.4 Write `growth_api/app/sql/005_money_multicurrency.sql`
    - `inr_to_minor(v NUMERIC) RETURNS BIGINT` as `round(v * 100)::bigint`, IMMUTABLE STRICT
    - `ADD COLUMN IF NOT EXISTS` for `payments.amount_minor`/`currency`, the ten commission columns
      (`amount_minor`, `amount_currency`, `base_minor`, `src_amount_minor`, `src_base_minor`,
      `src_currency`, `fx_rate`, `fx_source`, `fx_observed_at`, `fx_rate_date`) and
      `payouts.gross_minor`/`tds_minor`/`net_minor`/`currency`
    - Backfill guarded on `WHERE amount_minor IS NULL` (and `gross_minor IS NULL` for payouts),
      setting currency `'INR'`. The guard is what makes repeated application a no-op, and
      `migrate.run()` re-applies this file on every startup
    - `NOT NULL` promotions only after the matching backfill
    - `commissions_currency_mirror` CHECK added with the `DROP CONSTRAINT IF EXISTS` then `ADD`
      pattern `002` already uses for `drafts_kind_check`
    - Keep `amount_inr`, `base_inr`, `gross_inr`, `tds_inr` and `net_inr`. Dropping any of them makes
      `002`'s `affiliate_stats` fail to compile, which makes `migrate.run()` raise on every boot
    - _Requirements: 6.2, 7.1, 7.2, 7.3, 7.4, 7.5, 22.9_

  - [x] 2.5 Write the money schema example tests
    - The money column pairs exist on all three tables with the expected types and nullability
    - The 001-004 digests are unchanged and `migrate.run()` succeeds twice consecutively, which is
      what proves `002`'s view still compiles after the additive change
    - _Requirements: 6.1, 6.2, 7.5_

- [x] 3. Remaining Growth_OS schema
  - [x] 3.1 Write `growth_api/app/sql/006_commission_integrity.sql`
    - `ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_payment_id_status_key`
    - Add `adjustment_reason TEXT` and `provisional BOOLEAN NOT NULL DEFAULT false`, plus
      `commissions_adjustment_reason_check` tying `status = 'adjustment'` to a non-NULL reason drawn
      from `('refund_clawback','rate_correction')`
    - `uq_commissions_live_payment` — unique on `(payment_id)` where status is in
      `('pending','payable','paid')`
    - `uq_commissions_adjustment` — unique on `(payment_id, adjustment_reason)` where
      `status = 'adjustment'`, so a refund clawback and a rate correction on the same payment do not
      collide
    - `deferred_commissions` and `deferred_refunds`, both keyed on `payment_id`
    - Record in a comment why the composite constraint is dropped rather than kept: it admits one
      `adjustment` row per payment regardless of reason, and `on_refund`'s
      `ON CONFLICT DO NOTHING` would silently drop the second
    - _Requirements: 3.3, 3.4, 3.5, 9.5, 10.3, 11.2, 11.3, 22.9_

  - [x] 3.2 Write `growth_api/app/sql/007_saas_ingest.sql`
    - `product_events` gains `event_id`, `source` (CHECK in `('webhook','backfill','manual')`,
      default `'webhook'`), `source_ts` and `id_mismatch`
    - `uq_product_events_event_id` — unique on `(event_id)` **where `event_id IS NOT NULL`**, so the
      pre-feature rows do not all collide on NULL
    - `ingest_dead_letters` and `reconciliation_divergences` as specified in the design
    - _Requirements: 3.1, 3.2, 3.6, 5.4, 5.6, 22.9_

  - [x] 3.3 Write `growth_api/app/sql/008_linking_and_tokens.sql`
    - `affiliates.kind` (CHECK in `('creator','user_referrer')`, default `'creator'`) and
      `affiliates.saas_account_id`
    - `link_registry` with `uq_link_affiliate_confirmed` and `uq_link_account_confirmed`, both
      partial on `state = 'confirmed'` — the two directions of R9.6 as constraints, not code
    - `classification_history`
    - `creator_tokens` with `uq_creator_tokens_active` partial on `revoked_at IS NULL`, which is what
      makes "at most one active token per affiliate" structural
    - The one-time adoption insert from `affiliates.token`, guarded by `NOT EXISTS` so replay is a
      no-op
    - _Requirements: 8.8, 9.6, 9.8, 16.1, 22.9_

  - [x] 3.4 Write `growth_api/app/sql/009_fx_and_crm.sql`
    - `fx_rates` keyed on `(base, quote, rate_date)` with `CHECK (rate > 0)` — a zero or negative
      rate reaching this table would produce a zero or sign-flipped commission, and the database is
      the last place that can refuse it
    - `crm_links` keyed on `email_lower`, which is the uniqueness authority for R19.4
    - _Requirements: 6.6, 19.3, 19.4, 22.9_

  - [x] 3.5 Write `growth_api/app/sql/010_views.sql`
    - Redefine `affiliate_stats` over the minor-unit columns, keeping every existing column name and
      adding `*_minor` siblings so `dashboard.py`, `main.py`'s weekly report and `/admin/affiliates`
      keep reading the names they read today. This definition wins because `010` sorts after `002`
    - `creator_commission_rows` — one row per commission carrying `affiliate_id`, both currencies'
      base and resulting amounts, the rate, the status, the settling payout, and the referred
      account's signup date and current plan
    - `reconciliation_open` — unresolved divergence rows plus the count the dashboard KPI reads
    - Neither view masks an email; masking happens in `scope.py` on the way out
    - _Requirements: 5.5, 7.6, 14.2, 14.3, 14.4, 14.5, 22.9_

  - [x] 3.6 Write the migration invariance property test
    - **Property 10: The money migration is idempotent and conserves every total**
    - **Validates: Requirements 7.2, 7.3, 7.4, 7.6, 7.7, 22.6**
    - Seed generated rows with major-unit values, run the real `migrate.run()` n times, and compare.
      Running the shipped migration rather than a Python re-implementation is what makes this
      meaningful
    - Assert the tie behaviour directly against the database (`SELECT inr_to_minor(%s)`), including
      negative ties — the agreement between PostgreSQL's `round` and Python's `ROUND_HALF_UP` is the
      thing under test

- [~] 4. Checkpoint - schema and money representation
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 5. Event_Ingest: the new vocabulary, before any SaaS trigger exists
  - [x] 5.1 Create `growth_api/app/ingest.py`
    - `EVENT_NAMES` frozenset holding the five existing names and the seven new ones; `Accepted`
      frozen dataclass carrying `event_id`, `event`, `email`, `props`, `duplicate`; `Rejected`
      exception carrying status and a closed-vocabulary reason; `ingest(raw, parsed)` and
      `dead_letter(raw, reason)`
    - Fixed validation order: size over 65536 rejected before parsing → shape (`event`, `email`,
      `event_id`) → currency three uppercase letters present in `money.EXPONENTS` → per-event
      required fields → unknown name parked
    - `payment_succeeded` requires payment identifier, Money_Amount, plan and payment timestamp, and
      422s when any of the four is missing; `refunded` requires the refunded payment's identifier and
      a refund timestamp
    - An unknown event name is accepted, recorded and returns 202 — the deliberate asymmetry with a
      malformed payload, because an unknown name is how SaaS_Platform adds an event before Growth_OS
      knows about it
    - Recompute the Event_Id digest and compare: on mismatch **accept** and set `id_mismatch`, never
      reject. The unique index and `uq_commissions_live_payment` already hold the money invariant
    - Signature verification stays in `main.py`; `ingest.py` never sees the signature
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 3.1, 3.6_

  - [x] 5.2 Wire `POST /events` in `main.py` to `ingest.py` and add the dispatch table
    - Keep the route, the raw-body HMAC check and the 401-on-mismatch behaviour exactly as they are;
      a signature failure writes no Event_Store row and **no dead-letter row**
    - A single `INSERT ... ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING RETURNING id` commits before the
      response returns and tells the caller in one round trip whether the row was new. Not new → 200
      and no dispatch
    - Dispatch only for a new row: `signed_up` → consent then `attribute_signup` for analytics
      labelling only; `payment_succeeded` → `on_payment`; `refunded` → `on_refund`;
      `referral_linked` → `linking.record_relationship` then the late-relationship sweep;
      `plan_changed`/`subscribed`/`cancelled`/profile change → `crmsync.enqueue`; everything else
      recorded only
    - A dispatch handler raising after the commit returns 200, logs, and writes a
      `deferred_commissions` row where the handler was the Commission_Engine. The event is never lost
      because of a failure downstream of it
    - _Requirements: 1.3, 1.4, 2.7, 3.2, 3.6_

  - [~] 5.3 Accept the legacy `amount_inr` payload shape for one release
    - `amount_minor` plus `currency` when present; `amount_inr` read as
      `from_major(Decimal(value), "INR")` when not
    - This is the only way the ingest change can deploy before the SaaS triggers without a window in
      which live payments 422. `tests/test_growth.py` posts `amount_inr` throughout and is what keeps
      the legacy branch honest. Mark the branch with the removal condition in a comment
    - _Requirements: 1.4, 2.3, 6.2_

  - [x] 5.4 Create `tests/saas_strategies.py` with the payload and email strategies
    - `event_payload()` covering every field in the envelope table, present-but-empty variants, wrong
      types and near-miss event names
    - `email()` covering unicode local parts, quoted local parts, multiple `@`, a local part made
      entirely of the replacement character, a single-character local part, the empty string and
      `None` — each is a way `mask_email` can return its input
    - _Requirements: 2.3, 2.4, 17.2_

  - [~] 5.5 Write the signature verification property test
    - **Property 1: Signature verification admits exactly the correctly signed bodies**
    - **Validates: Requirements 1.2, 1.3**

  - [~] 5.6 Write the rejected-payload property test
    - **Property 2: A rejected payload is recorded once, and nothing downstream happens**
    - **Validates: Requirements 2.3, 2.4, 3.6**

  - [~] 5.7 Write the currency refusal property test
    - **Property 3: An unrecognised currency code is refused everywhere it is read**
    - **Validates: Requirements 2.8, 6.3**

  - [ ]* 5.8 Write the payload round-trip property test
    - **Property 4: Every supplied payload field round-trips out of Event_Store**
    - **Validates: Requirements 2.5, 2.6, 21.1, 21.2, 21.3, 21.4, 21.5, 21.6, 21.8**

  - [ ]* 5.9 Write the unknown-event property test
    - **Property 5: An unknown event name is parked, never dispatched**
    - **Validates: Requirements 2.7**

  - [~] 5.10 Write the Event_Ingest example tests
    - One case per event name asserting acceptance and the expected dispatch
    - One latency example asserting the accepted-payload response with a generous bound; the
      durability half of R1.4 belongs to Property 6
    - Replace the ten-day event-absence churn heuristic in `NUDGE_SQL` with `last_active_at`, and
      cover it
    - _Requirements: 1.4, 2.1, 2.2, 21.2, 21.5, 21.6_

- [ ] 6. Fx_Rate_Record lookup
  - [x] 6.1 Create `growth_api/app/fx.py`
    - `FxRate` frozen dataclass; `RateUnavailable`; `rate_for(base, quote, on)`
    - Source is Frankfurter at `FX_RATE_BASE_URL`, defaulting to `https://api.frankfurter.dev`, with
      `FX_RATE_API_KEY` empty by default and sent as a bearer token when set
    - Record the **returned** publication date as `rate_date` and `observed_at`, never the requested
      date. That is what makes the stored record true regardless of the provider's gap-filling rule
    - `RateUnavailable` on unreachable, timeout, non-2xx, absent pair, or a rate that is zero,
      negative or non-numeric
    - Cache in `fx_rates` keyed on `(base, quote, rate_date)`, so one lookup serves every commission
      for that pair and day and the multi-currency tests run with no network by seeding the cache
    - _Requirements: 6.6_

  - [~] 6.2 Write the FX example tests
    - Each failure mode returns `RateUnavailable`; a weekend request records the returned date; a
      cached pair issues no HTTP call; a zero rate is refused by the table's CHECK
    - _Requirements: 6.6_

- [ ] 7. Commission_Engine
  - [x] 7.1 Rewrite `on_payment` in `affiliates.py`
    - Signature becomes `on_payment(email, payment_id, amount: Money, plan, paid_at)`
    - Eligibility comes from the SaaS relationship record, not from a click. Stop consulting the
      click window; `AFF_COOKIE_DAYS` survives only as the window within which a `clicks` row may be
      *labelled* against a signup, and the `no matching click within window` flag reason is retired.
      Self-referral and disposable-domain checks stay
    - Store the source Money_Amount, the Settlement_Currency Money_Amount, the rate applied and the
      Fx_Rate_Record when the currencies differ. When they match, the FX columns stay NULL and
      `src_*` mirrors the settlement amount
    - No relationship → record the payment, write a `deferred_commissions` row with reason
      `no_relationship`, create no commission
    - No FX rate → record the payment, write `deferred_commissions` with reason `fx_unavailable`,
      create no commission. Never guess a rate
    - Relationship created after the first non-refunded payment → status `flagged`, surfaced for admin
      review
    - Replace the `days > RECURRING_MONTHS * 30.5` approximation with a calendar-month interval so
      "twelve months" means twelve months
    - Referrer equal to payer → relationship `rejected` with reason `self-referral`, no commission
    - _Requirements: 3.5, 6.6, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 13.1, 13.2, 13.5, 13.6, 13.7_

  - [x] 7.2 Rewrite `on_refund` in `affiliates.py` and void the matching reward in `referrals.py`
    - `pending` or `payable` with no payout → status `clawed_back`
    - `paid` → one adjustment row carrying the negated settlement Money_Amount and
      `adjustment_reason = 'refund_clawback'`, so the insert lands in `uq_commissions_adjustment`
      rather than colliding with a rate correction
    - Unknown payment → a `deferred_refunds` row rather than a dropped event
    - A `pending` or `ready` referral reward becomes `void`
    - _Requirements: 3.4, 11.1, 11.2, 11.3, 11.6_

  - [~] 7.3 Add `retry_deferred` and `POST /commissions/retry-deferred`
    - Applies deferred refunds, creates commissions whose relationship arrived late, and retries
      commissions deferred for a missing FX rate
    - `Depends(require_key)`, matching every other n8n-called endpoint; it renders no page, so
      Role_Rank does not apply
    - A deferral past `COMMISSION_RETRY_LIMIT` stops being retried, keeps its `last_error` and is
      listed on the admin reconciliation page. A silently abandoned deferral is the worst outcome
      available
    - _Requirements: 3.4, 3.5_

  - [~] 7.4 Write the single-live-commission property test
    - **Property 6: At most one live commission per payment, under any sequence of operations**
    - **Validates: Requirements 1.4, 3.2, 3.3, 10.3**

  - [~] 7.5 Write the out-of-order convergence property test
    - **Property 7: Late events converge on the in-order result**
    - **Validates: Requirements 3.4, 3.5, 10.4, 10.5, 10.6**
    - Generate across month ends and 29 February, which is where the retired 30.5-day approximation
      was wrong

  - [~] 7.6 Write the commission self-explanation property test
    - **Property 9: A commission row explains itself**
    - **Validates: Requirements 6.6, 10.7**

  - [~] 7.7 Write the clicks-cannot-move-money property test
    - **Property 19: Clicks cannot move money**
    - **Validates: Requirements 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 13.7**

  - [~] 7.8 Write five of the six R22.4 named example tests
    - `test_commission_created_at_tier_rate`
    - `test_second_delivery_creates_no_second_commission`
    - `test_refund_clawbacks_a_payable_commission`
    - `test_refund_after_payout_writes_one_negated_adjustment`
    - `test_usd_payment_produces_inr_commission_with_fx_record`
    - The TDS example lands in task 13.5
    - _Requirements: 22.4_

- [~] 8. Checkpoint - ingest and commission engine
  - Ensure all tests pass, ask the user if questions arise.

- [~] 9. Referrer_Classifier, Link_Registry and Unmatched_Queue
  - [~] 9.1 Create `growth_api/app/linking.py`
    - `classify`, `rate_for`, `record_relationship`, `propose_link`, `confirm_link`, `unmatched`
    - Classification is a lookup, not a heuristic: a confirmed `link_registry` row means
      Creator_Referrer, its absence means User_Referrer. An email match between `affiliates.email`
      and a SaaS account is recorded as a **proposed** link and classifies nobody
    - Rate: `rate_override` when present, else the `AFF_TIERS` rate for the affiliate's active paid
      user count, else `REF_USER_RATE_PCT` (default 20) for a User_Referrer
    - While a referrer sits in Unmatched_Queue, commissions are created at the User_Referrer rate
      with `provisional = true`
    - On confirmation, each provisional commission is recomputed at the Creator_Referrer rate and
      **one adjustment row per commission** is written with `adjustment_reason = 'rate_correction'`
      and the amount equal to the difference. Recomputing in place would make a settled payout
      statement false
    - Record classification changes in `classification_history` with the previous classification, the
      new one, the actor and the timestamp
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 9.1, 9.2, 9.4, 9.5, 9.6_

  - [~] 9.2 Add the Unmatched_Queue page and both confirmation routes
    - `/admin/unmatched` listing the referrer account identifier, the referral code, the count of
      referred accounts, the provisional commission total and any proposed link
    - The admin confirmation action carries `Depends(require_admin)`
    - The creator confirmation route resolves the Creator_Token through `tokens.resolve` and records
      the token used, the confirmation timestamp and a hash of the request source address using the
      existing `_h()` helper
    - _Requirements: 9.1, 9.3, 9.7, 9.8, 9.9_

  - [~] 9.3 Write the classification property test
    - **Property 11: Classification and rate follow the registry, never an email match**
    - **Validates: Requirements 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 9.1, 9.2, 9.4**

  - [~] 9.4 Write the adjustment conservation property test
    - **Property 12: Adjustments are conserved, bounded and do not collide**
    - **Validates: Requirements 9.5, 11.2, 11.3**
    - Include the case this feature exists to fix: a `rate_correction` already present on a payment
      that is then refunded, so the `refund_clawback` insert must not be silently dropped

  - [~] 9.5 Write the link bijection property test
    - **Property 27: Confirmed links form a partial bijection, and classification changes replay**
    - **Validates: Requirements 8.8, 9.3, 9.6, 9.7, 9.8**

  - [~] 9.6 Write the classification example test
    - Classification reads `link_registry` and the relationship record, and never `clicks`
    - _Requirements: 8.1_

- [ ] 10. Token_Manager
  - [~] 10.1 Create `growth_api/app/tokens.py`
    - `issue`, `rotate`, `revoke_all`, `resolve`
    - `rotate` issues `secrets.token_urlsafe(24)` — 192 bits — and revokes the previous token **in
      the same transaction**, which needs a single `db.conn()` block rather than two `q()` calls
    - `creator_tokens` is the authority; `affiliates.token` is maintained as a mirror of the current
      active token because `invite_affiliate`, `/contract/{token}` and the payout statement email all
      build links from it
    - No fixed-calendar expiry
    - Rotation queues a message carrying the new portal link through `save_draft`, so it passes the
      compliance gate like every other outbound message
    - _Requirements: 16.1, 16.3, 16.4, 16.5_

  - [~] 10.2 Add the rotate and revoke routes and the status-driven revocation hook
    - Both routes carry `Depends(require_admin)`
    - The affiliate status handler calls `tokens.revoke_all` and NULLs the mirror when a status
      becomes `terminated` or `declined`, which makes `/contract/{token}` 404 as well. Statuses
      `invited`, `active` and `paused` keep accepting the current token
    - _Requirements: 16.3, 16.6, 16.7, 16.8_

  - [~] 10.3 Write the token lifecycle property test
    - **Property 23: Exactly one Creator_Token is active, at every point in any lifecycle**
    - **Validates: Requirements 16.1, 16.3, 16.4, 16.5, 16.6, 16.7**

- [x] 11. Email_Mask
  - [x] 11.1 Create `growth_api/app/mask.py`
    - `REPLACEMENT = "*****"` as a fixed run, so its length carries no information about the input.
      A run proportional to the local part's length would leak the length, and for a short local part
      that materially narrows a guess
    - `mask_email` returns the first character of the local part, then `REPLACEMENT`, then `"@"` and
      the domain unchanged, so `"alice@vyomquant.in"` and `"a@vyomquant.in"` both produce
      `"a*****@vyomquant.in"`
    - A degenerate input — `None`, the empty string, no `"@"`, an empty local part — returns the
      constant `REPLACEMENT` with no domain. Returning the input unchanged is exactly how a full
      address reaches a page
    - Standard library only
    - _Requirements: 17.1, 17.3_

  - [x] 11.2 Write the masking bound property test
    - **Property 16: Email_Mask discloses at most the first character**
    - **Validates: Requirements 17.1, 17.2, 17.3, 22.7**
    - State the property structurally — the output's local part **equals** `input_local[:1] +
      REPLACEMENT`, so its length is exactly `1 + len(REPLACEMENT)` regardless of input length. A
      substring search would false-pass on an input whose characters coincide with the replacement run

- [ ] 12. Scoped_Accessor and Creator_Portal
  - [~] 12.1 Create `growth_api/app/scope.py`
    - `Scope` frozen dataclass; `ScopedAccessor.for_token` as the **only** constructor, returning
      `None` when the token does not resolve to exactly one affiliate, so no instance exists without
      a bound identifier
    - `summary`, `referred_accounts`, `commissions`, `payouts`, `payout_commissions`,
      `clicks_by_content`, each issuing exactly one query through a private `_q(sql, params)` that
      asserts the bound affiliate identifier is among the parameters and raises otherwise
    - `payout_commissions(payout_id)` carries both `payout_id = %s` **and** `affiliate_id = %s`, so a
      guessed payout identifier from another creator returns zero rows
    - Apply `mask.mask_email` on the way out of `referred_accounts`
    - Record row-level security as the documented upgrade path in the module docstring, naming
      Scoped_Accessor as this feature's enforcement mechanism
    - _Requirements: 15.1, 15.2, 15.3, 15.6, 15.7, 17.4_

  - [~] 12.2 Create `growth_api/app/portal.py` and move `GET /p/{token}` out of `affiliates.py`
    - Same path. `portal.py` imports `scope`, `money`, `mask` and the product facts, and **must not
      import `db`** — that import boundary is the mechanism for R15.1 and R15.6, and it makes the
      claim "the portal issues no query outside Scoped_Accessor" a property of the import graph
    - Render the ten retained displays; one row per referred account with masked email, signup date,
      current plan and commission total; one row per commission with date, base Money_Amount, rate
      applied, resulting Money_Amount and status; the source amount, settlement amount and rate
      wherever an Fx_Rate_Record is present; and the commissions each payout settled
    - Every claim about VyomQuant comes from `growth_api/app/data/product_facts.json`. No profit,
      return or win-rate figure anywhere
    - A token that does not resolve, or resolves to a revoked token, yields 404 with no rendered
      data — 404 rather than 403, so a probe cannot distinguish a wrong token from a revoked one
    - Remove the old `dashboard(token)` handler from `affiliates.py`
    - _Requirements: 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 15.1, 15.5, 16.2, 17.4, 17.5, 18.2_

  - [~] 12.3 Add the `affiliate_world()` strategy to `tests/saas_strategies.py`
    - Two or more affiliates with **disjoint, distinguishable** generated values: distinct email
      domains, distinct amount ranges, distinct codes
    - This is what decides whether the isolation property is worth having. If both affiliates can
      draw the same referred email or the same commission amount, a leak of B's row into A's page is
      indistinguishable from A's own data and the test passes while the defect ships
    - _Requirements: 15.4, 22.5_

  - [~] 12.4 Write the creator isolation property test
    - **Property 14: Creator row isolation**
    - **Validates: Requirements 15.4, 22.5**
    - Build two affiliates from `affiliate_world()`, render for the first, and assert the returned
      markup contains no value drawn from the second
    - Implement the false-negative guard: also assert that at least one of A's own values **is**
      present, so the test cannot pass against an empty page. A property that passes on an empty
      string is not a property

  - [~] 12.5 Write the non-resolving token property test
    - **Property 15: A token that is not an active token reveals nothing**
    - **Validates: Requirements 15.5, 16.2**

  - [ ]* 12.6 Write the portal rendering property test
    - **Property 20: The portal renders every documented row and field**
    - **Validates: Requirements 14.1, 14.2, 14.3, 14.4, 14.5, 17.4**

  - [~] 12.7 Write the portal disclosure property test
    - **Property 21: The portal discloses no forbidden figure, no full address and no session**
    - **Validates: Requirements 14.7, 17.5, 18.2**

  - [~] 12.8 Write the scoped-query property test
    - **Property 22: Every query Scoped_Accessor issues carries the resolved affiliate identifier**
    - **Validates: Requirements 15.2, 15.3**

  - [~] 12.9 Write the import-boundary and masking example tests
    - `portal.py`'s imports exclude `db`, and `scope.py` is the only module issuing creator-scoped SQL
    - The portal template interpolates from `product_facts.json` and holds no hardcoded claim string
    - The admin area shows the unmasked address to a signed-in admin and refuses below admin
    - The `scope.py` docstring and the README record row-level security as the upgrade path
    - _Requirements: 14.6, 15.1, 15.6, 15.7, 17.6_

  - [x] 12.10 Record the row-level-security upgrade path in the README
    - A subsection naming Scoped_Accessor as this feature's enforcement mechanism and row-level
      security on the creator-readable tables as the upgrade path
    - _Requirements: 15.7_

  - [ ]* 12.11 Draft the row-level-security policy set as a future migration note under `docs/`
    - The concrete `ENABLE ROW LEVEL SECURITY` statements and policy predicates per creator-readable
      table, plus the connection-role change they require
    - Genuinely deferrable: R15.7 is satisfied by task 12.10. Keep this out of
      `growth_api/app/sql/`, because `migrate.run()` applies every file there on every startup
    - _Requirements: 15.7_

- [ ] 13. Payout_Engine
  - [~] 13.1 Rewrite `run_payouts` over Settlement_Currency
    - Aggregate commissions by their settlement minor-unit column, so a creator with USD and INR
      referrals receives one INR payout
    - Run over Creator_Referrer and User_Referrer commissions alike, creating a lightweight
      `affiliates` row with `kind = 'user_referrer'` at first commission so one `payouts` table, one
      TDS calculation and one `/admin/payouts` page serve both populations
    - A missing PAN indicator or payout method produces a payout row with status `held` and a
      recorded reason, instead of today's silent skip. A held payout still carries its gross, TDS and
      net, so the statement is correct the moment the gap is filled
    - Promote to `payable` only commissions older than `AFF_HOLD_DAYS` whose payment holds no refund
      timestamp
    - Queue the gross/TDS/net statement through `save_draft`
    - `AFF_MIN_PAYOUT_INR` and `TDS_THRESHOLD_INR` keep their names and are read as
      Settlement_Currency amounts. Renaming them would make every existing deployment's `.env` fall
      back to the code default, moving a live payout threshold and a live tax threshold without
      anyone editing a number. Document the misleading suffix in `.env.example` and in the code
    - _Requirements: 6.7, 11.4, 11.5, 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.9_

  - [~] 13.2 Add the admin form that sets the PAN indicator and the payout method
    - `affiliates.pan_provided` and `affiliates.payout_method` already exist in `002` and are already
      displayed on `/admin/payouts`, but nothing sets them. Add the form and handler, with
      `Depends(require_admin)`
    - Source no PAN value from SaaS_Platform and store none anywhere: `pan_provided` stays a boolean
    - _Requirements: 21.7, 21.8_

  - [~] 13.3 Write the refund and promotion property test
    - **Property 13: Refund and promotion land every row in its documented status**
    - **Validates: Requirements 11.1, 11.4, 11.5, 11.6**

  - [~] 13.4 Write the payout and TDS property test
    - **Property 24: Payouts are built in Settlement_Currency, once per period, with TDS at the threshold**
    - **Validates: Requirements 6.7, 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.9**

  - [~] 13.5 Write the payout example tests
    - `test_tds_deducted_only_once_the_fy_threshold_is_crossed` — the sixth R22.4 scenario
    - Recording a settlement reference sets status `paid` and stores the reference, the settlement
      timestamp and the acting user identifier
    - _Requirements: 12.7, 12.8, 22.4_

- [~] 14. Checkpoint - linking, portal and payouts
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 15. CRM_Sync into Twenty
  - [~] 15.1 Extract `integrations.call_action` as the single outbound entry point
    - `call_action(provider, action, *, path_params=None, payload=None, timeout=10)` refuses any pair
      absent from `ACTIONS`, percent-encodes every path parameter, and accepts no caller-supplied
      origin. `run_integration_action` delegates to it and keeps its HTTP-specific concerns — the
      payload allow-list, the 422s, the method guards
    - One outbound path matters more than avoiding the refactor: two paths means two places where a
      credential could be logged, a redirect followed cross-host, or a response body leaked into an
      error message. The existing tests for `run_integration_action` are the check that behaviour is
      preserved
    - Keep the existing status mapping: 401/403 → 502 "rejected credentials or permissions", 429 →
      503, other non-2xx → 502 with the status number, unreachable → 502 with the exception's type
      name. No response body, header or origin in any message
    - _Requirements: 19.1, 19.2, 22.3_

  - [~] 15.2 Add the three catalog entries and update the mirrored allow-list
    - `("twenty", "find_person")` GET `/rest/people?filter=emails.primaryEmail[eq]:{email}&limit=1`
    - `("twenty", "update_person")` PATCH `/rest/people/{person_id}`
    - `("sentry", "resolve_issue")` PUT `/api/0/issues/{issue_id}/`
    - The two write actions match neither `create_*` nor `*_draft`, so each needs a
      `CATALOG_EXEMPTIONS` entry with a written reason. `catalog_violations` rule 2 stays unexempted,
      which is what confirms neither path contains a transmit segment
    - `tests/test_prop_action_payloads.py::test_the_mirrored_allow_list_covers_every_write_action`
      asserts `set(ALLOWED) == set(WRITE_KEYS)` and **fails** the moment these join the catalog. Add
      the matching `ALLOWED` and `MINIMAL` entries and update the test
    - _Requirements: 19.7, 20.5, 22.8_

  - [~] 15.3 Create `growth_api/app/crmsync.py`
    - `sync_person(email, *, name, subscription_state)`
    - Claim the identity first: `INSERT INTO crm_links (email_lower) VALUES (lower(email)) ON CONFLICT
      DO NOTHING RETURNING email_lower`. The Growth_OS primary key decides uniqueness once, under
      PostgreSQL's serialisation rather than the network's. A bare remote lookup-then-create is a
      race in which two deliveries both observe "absent" and both create
    - Then: newly claimed or `claimed` with a NULL person id → look up remotely by filtered email,
      create only when absent, store `twenty_person_id`, set `state = 'linked'`. Already `linked` →
      PATCH name and subscription state
    - Bounded exponential backoff to `CRM_SYNC_MAX_ATTEMPTS` (default 5) at 1, 2, 4, 8, 16 seconds
      with jitter, recording `attempts` and `last_error`. On exhaustion the row moves to `failed`, a
      dead-letter row is written to the R3.6 store, and processing continues with the remaining
      records
    - Send no message to any person; write only record fields
    - _Requirements: 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7_

  - [~] 15.4 Write the CRM identity property test
    - **Property 17: One Twenty person per email, under any delivery order or letter case**
    - **Validates: Requirements 19.1, 19.2, 19.3, 19.4**

  - [ ]* 15.5 Write the CRM retry property test
    - **Property 29: CRM retry is bounded, and exhaustion does not stop the batch**
    - **Validates: Requirements 19.5, 19.6**

  - [~] 15.6 Write the catalog example test
    - `catalog_violations()` returns empty with the two new write actions and their exemption reasons
      present, which is how R19.7 becomes checkable by an existing test rather than by inspection
    - _Requirements: 19.7_

- [ ] 16. The registry change and the Error_Bridge
  - [x] 16.1 Edit `growth_api/app/registry.py`
    - Sentry's tier `declared` → `native`, with the full entry from the design: `probe_auth="bearer"`,
      `default_probe_path="/api/0/projects/"`, `probe_secret_envs=("SENTRY_AUTH_TOKEN",)`,
      `action_secret_envs=("SENTRY_AUTH_TOKEN",)`, `route="/admin/products/sentry"`,
      `route_min_role="admin"`, `read_actions=("list_issues",)`, `write_actions=("resolve_issue",)`
    - `FIRST_BATCH` seven keys → eight with `sentry`; `BACKLOG_TWELVE` twelve → eleven without it
    - `OVERLAP_MEMBERSHIPS["error_tracking"]` and `_CENSUS_SIZE = 19` both unchanged, because
      GlitchTip is retained
    - Sentry's `backlog_reason` records the host-capacity rationale: 2 cores and 1.9 GiB available
      against a 4-core, 16-GiB requirement. GlitchTip's records the withdrawal in favour of Sentry
    - Keep `vendored_dir="sentry-master"`: it names the tree the pinned version was read from, which
      `scripts/capture_pinned_versions.py` and `docs/pinned-versions.md` both still do
    - Do **not** add `SENTRY_ORG_SLUG` to `action_secret_envs`. `safe._secret_values()` redacts every
      declared credential value of six characters or more from every log record, and an org slug is a
      readable word — declaring it would redact the company name from log lines across the whole
      application
    - Update the two roster prose comments to eight and eleven, and the census message
    - _Requirements: 20.2, 20.3, 20.8_

  - [x] 16.2 Update both copies of the connector roster assertion
    - `tests/test_integration_actions.py::test_all_seven_connectors_are_registered` and
      `tests/test_integration_connectors.py::test_all_seven_connectors_are_registered` hold the same
      exact seven-key set and both **fail**. Change each to the eight-key set including `sentry`, and
      rename the test with it so the name stops lying
    - _Requirements: 20.8, 22.8_

  - [x] 16.3 Regenerate the derived docs and add the non-registry variables to `EXTRAS`
    - Add `SENTRY_ORG_SLUG` and `SENTRY_DSN` to `scripts/sync_env_example.py`'s `EXTRAS`, which exists
      for variables `integrations.py` reads that the registry does not model as credentials, along
      with `SAAS_READONLY_DSN`, `PAYOUT_SETTLEMENT_CURRENCY`, `REF_USER_RATE_PCT`, `FX_RATE_BASE_URL`,
      `FX_RATE_API_KEY`, `CRM_SYNC_MAX_ATTEMPTS`, `FX_DEFER_ALERT_HOURS` and
      `COMMISSION_RETRY_LIMIT`, each with a safe default or an empty value
    - Run `python scripts/sync_env_example.py` and `python scripts/sync_readme_products.py`. Sentry
      joins `PROBEABLE`, so `.env.example` gains its block and the README table's `tier_text` moves
      from "Planned" to "Built in"
    - This clears `TestGeneratedDocsAreInSync` and
      `TestEnvExample::test_every_declared_variable_has_a_placeholder`, both of which **fail** until
      the generators are re-run
    - _Requirements: 22.1, 22.8_

  - [~] 16.4 Create `growth_api/app/errors.py` and dispatch to it from `products.py`
    - `Issue` frozen dataclass; `list_unresolved(limit=50)` against
      `GET /api/0/organizations/{org_slug}/issues/`, which applies a default `is:unresolved` query;
      `resolve(issue_id, *, actor_id)` via `PUT /api/0/issues/{issue_id}/` with
      `{"status": "resolved"}`, recorded through `audit()`
    - `origin` reads the Sentry tag `system:saas` or `system:growth-os`, falling back to `"unknown"`
      when the tag is absent — which is what every issue reported before this feature looks like.
      Sentry's `culprit` and `platform` are not reliable for this
    - `products.py` gains `_PANEL_RENDERERS: dict[str, Callable]`, consulted in place of the generic
      `_read_panels` when a product has a richer page. Validation rule 5 fixes Sentry's route at
      `/admin/products/sentry`, so the Error_Bridge page has to **be** that page
    - The page and the resolve action both require Role_Rank `admin` or above: the route carries
      `Depends(require_admin)` plus the in-handler check against the entry's recorded `route_min_role`
    - No retry on a failed call: an admin clicked a button and is watching, so the honest answer is
      the failure
    - The Sentry token needs no new redaction code — declaring it in `probe_secret_envs` puts it in
      `registry.secret_env_names()`, which `safe._secret_values()` already reads on every call
    - _Requirements: 20.4, 20.5, 20.6, 20.7, 20.9_

  - [~] 16.5 Initialise Sentry in Growth_OS with the system tag
    - In `main.py`, initialise the SDK when `SENTRY_DSN` is set and no-op when it is not, setting the
      tag `system=growth-os`. Add `sentry-sdk` to `growth_api/requirements.txt`; it is a runtime
      dependency, unlike the test-only line
    - _Requirements: 20.1_

  - [ ]* 16.6 Write the Error_Bridge rendering property test
    - **Property 28: The Error_Bridge renders every issue field, and is honest about origin**
    - **Validates: Requirements 20.4**

  - [~] 16.7 Write the registry and Error_Bridge example tests
    - The Sentry entry's tier, `memory_note` and `backlog_reason`, including the capacity figures
    - The roster frozensets, the census size, the four overlap memberships, and GlitchTip's recorded
      withdrawal
    - Every native entry's `route_min_role` ranks at or above `admin`, and `ROLE_RANK` still equals
      the four documented pairs
    - The resolve stub received `PUT` with status resolved, and an audit row names the actor
    - _Requirements: 18.1, 18.3, 20.2, 20.3, 20.5, 20.8_

  - [~] 16.8 Re-confirm the six order-dependent assertions the registry edit does not break
    - These still pass and must be **run and confirmed**, not assumed:
      `tests/test_registry_import.py` `PURITY_GUARD` `len(reg.REGISTRY) == 19`,
      `test_importing_the_registry_opens_no_socket_and_needs_no_database`'s `"entries 19"`, and
      `test_the_shipped_registry_is_the_validated_output_not_the_raw_list`'s `== 19` — all three hold
      because GlitchTip is retained
    - `tests/test_platform_examples.py`'s `NATIVE = next(... tier == "native")` still selects
      `chatwoot` under the case-folded label sort; `tests/test_prop_readiness_states.py` and
      `tests/test_prop_secret_leakage.py`'s `CONNECTOR = next(... auth_kind == "bearer")` still
      selects `mautic`, which sorts before `sentry`. Both are order-dependent selections, so
      re-confirm and pin the expectation where the test reads better for it
    - `tests/test_sidebar_layout.py` builds a declared `sentry` entry inline as a local fixture, so it
      still passes. Retarget it at a key that is still declared so it stops misleading a reader
    - `tests/test_repo_state.py::TestReadme::test_every_product_appears_in_the_table` still passes;
      Sentry's pinned version is unchanged
    - _Requirements: 20.8, 22.8_

- [ ] 17. [SaaS repo] Webhook_Bridge, Readonly_Role and Readonly_View
  - Every task in this group lands in `github.com/Narendra2212/vyomquant-saas`, **not** in this
    repository. Clone for reference: `C:\Users\aa\AppData\Local\Temp\vqsaas`. The pull request
    contains only `.sql` files, so no SaaS application code changes
  - [~] 17.1 [SaaS repo] Add the `growth_os` schema, `emit_event()` and the row triggers
    - Numbered, idempotent migration creating schema `growth_os` with `webhook_secret()` selecting
      from `vault.decrypted_secrets` by name, `growth_events_url()`, `build_event(table, op, new,
      old)` and `emit_event()` as a `SECURITY DEFINER` trigger function
    - `emit_event` signs `payload::text` with `extensions.hmac(body, secret, 'sha256')` hex-encoded
      into `X-Signature` and POSTs through `net.http_post`. The secret is never written into the
      function body: `pg_net` calls are visible in `net._http_response`, and a function body is
      readable by anyone who can read `pg_proc`
    - `build_event` maps a table and operation to one of the twelve event names and projects only the
      columns that name needs, returning NULL for a change that carries no event. That keeps the
      64-KiB bound easy to honour and keeps columns Growth_OS has no business seeing out of the
      payload entirely
    - Event_Id is deterministic: `encode(digest(concat_ws(':', TG_TABLE_SCHEMA, TG_TABLE_NAME, <pk
      text>, TG_OP, <row change timestamp>), 'sha256'), 'hex')`. A replayed delivery collides on the
      Event_Store unique index, a Backfill row computes the same id from `Readonly_View`, and a
      manual re-trigger during an incident cannot double-pay
    - Triggers on `profiles`, `referral_relationships`, `referral_codes`, `referral_commissions` and
      the payment and subscription tables
    - **Apply only after the Growth_OS ingest change from task group 5 is deployed.** A trigger
      firing into an ingest that does not know the event name produces a 422 and a dead-letter row
      instead of an event
    - _Requirements: 1.1, 1.2, 1.5, 1.6, 3.1_

  - [~] 17.2 [SaaS repo] Add the `Readonly_Role` migration
    - Numbered, idempotent, following `047_tenant01_restricted_payment_methods_role.sql`
    - `NOSUPERUSER NOBYPASSRLS`, `USAGE` on the view schema and `SELECT` on the views only, and no
      privilege on any table
    - `REVOKE ALL ON SCHEMA public FROM growth_readonly` explicitly rather than assumed: the default
      `PUBLIC` grant on `public` is exactly the hole this role exists to avoid
    - _Requirements: 4.1, 4.2, 4.6_

  - [~] 17.3 [SaaS repo] Define the `Readonly_View` set
    - `growth_ro.accounts` (account id, lower-cased email, created_at, current plan, subscription
      state, last_active_at), `growth_ro.payments` (payment id, account id, amount minor units,
      currency, paid_at, refunded_at, plan), `growth_ro.referral_relationships` (referrer account id,
      referred account id, code, created_at, status), `growth_ro.referral_codes` (code, owner account
      id, created_at)
    - No view exposes a PAN, a payment instrument, a telephone number or a credential, which is how
      R17.5 is enforced at the boundary rather than at the renderer
    - _Requirements: 4.3_

  - [~] 17.4 [SaaS repo] Initialise Sentry with the `system:saas` tag
    - Report into the same project as Growth_OS, tagging `system=saas`
    - _Requirements: 20.1_

  - [~] 17.5 [SaaS repo] Add the role-privilege verification tests
    - `rolsuper` and `rolbypassrls` are both false for the role
    - `has_table_privilege` is false for every write verb across every object, and true for SELECT on
      each view
    - Each view's column set equals the documented set
    - _Requirements: 4.1, 4.2, 4.3, 10.2_

  - [ ]* 17.6 [SaaS repo] Add the live delivery smoke checks
    - Insert a row and assert a `product_events` row appears in Growth_OS; `pg_trigger` names the
      expected table set; the Sentry token holds `event:read` and `event:write`
    - Optional because these run against the live systems rather than in CI
    - _Requirements: 1.1, 1.6, 3.1, 20.6_

- [ ] 18. Backfill, Reconciler and the admin reconciliation surface
  - [~] 18.1 Create `growth_api/app/saaslink.py`
    - `readonly()` context manager reading `SAAS_READONLY_DSN`, raising `Unavailable(NOT_CONFIGURED,
      check_vars=["SAAS_READONLY_DSN"])` when unset, and setting `c.read_only = True` so a write is
      refused twice — once by the missing privilege and once before it leaves the client. Separate
      from `db.conn()` on purpose: a helper that could return either database would eventually return
      the wrong one
    - `Range(start, end)` with an exclusive end; `backfill(window, *, limit=5000)` reading through
      `Readonly_View`, deriving the same Event_Id the trigger would have produced and inserting with
      `ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING`
    - `reconcile(window)` comparing `account_count`, `payment_count`, `payment_total_{CCY}` grouped by
      currency and never summed across currencies, `refund_count`, `relationship_count`, and
      recording `delivery_lag_seconds` as a p50-and-max observation rather than a comparison
    - `SELECT` only against SaaS_Platform and `INSERT` only into `reconciliation_divergences`. It
      never touches `payments`, `commissions` or `payouts` — stated as a prohibition, because the
      tempting next feature is an auto-fixer that would rewrite money with no human in the loop
    - A refused query is recorded with `safe_detail(Reason.CONFIGURATION_ERROR,
      check_vars=["SAAS_READONLY_DSN"])` and the remaining measures are still attempted. A partial
      comparison still finds divergence; a failed run finds none
    - _Requirements: 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.6, 5.7_

  - [~] 18.2 Add the endpoints and the `/admin/reconciliation` page
    - `POST /saas/reconcile` and `POST /commissions/retry-deferred` both carry
      `Depends(require_key)`; neither renders a page
    - `POST /saas/backfill` is admin-started over a bounded range from a form on the admin page,
      because an unbounded historical load is not something a cron expression should be able to start
    - `/admin/reconciliation` carries `Depends(require_admin)` and lists unresolved divergences, the
      dead-letter rows with their reasons, the `id_mismatch` rows, and deferrals past
      `COMMISSION_RETRY_LIMIT`
    - _Requirements: 3.6, 5.1, 5.4, 5.5_

  - [~] 18.3 Add the dashboard KPI cards
    - The unresolved divergence count beside "Commissions owed", linking to `/admin/reconciliation`,
      read from `reconciliation_open`
    - The count of deferrals older than `FX_DEFER_ALERT_HOURS` (default 24)
    - _Requirements: 5.5_

  - [~] 18.4 Write the reconciliation property test
    - **Property 18: Reconciliation reports exactly the measures that differ, and writes nothing else**
    - **Validates: Requirements 4.5, 5.2, 5.4, 5.5, 5.6, 5.7**
    - Include a negative delivery lag under clock skew, recorded rather than clamped or dropped

  - [~] 18.5 Write the read-only path example tests
    - With `SAAS_READONLY_DSN` unset, both endpoints report not-configured naming that variable and
      touch no table
    - Backfill over a stubbed `Readonly_View` writes the expected Event_Store rows
    - The reconcile report names all six measures
    - _Requirements: 4.3, 4.4, 5.1, 5.3_

- [x] 19. Scheduling
  - [x] 19.1 Add the two workflows to the generator and regenerate
    - In `scripts/build_workflows.py`, add `14_saas_reconcile.json` — daily after the backup window,
      calling `POST /saas/reconcile` and notifying when the divergence count is above zero — and
      `15_commission_retry.json` — hourly, calling `POST /commissions/retry-deferred`
    - Different periods on purpose: reconciliation is expensive enough to want once a day, while a
      deferred commission is money a creator is owed and should not wait up to 24 hours for a
      `referral_linked` event that arrived five minutes late
    - Both go through the generator, never hand-written JSON. Re-run
      `python scripts/build_workflows.py`, and import inactive through `scripts/n8n-import.sh`
    - _Requirements: 5.3_

- [ ] 20. Cross-cutting guards
  - [~] 20.1 Write the route role property test
    - **Property 25: Every route this feature adds enforces its recorded minimum role**
    - **Validates: Requirements 9.9, 12.8, 16.8, 18.4, 18.5, 20.9**
    - The Creator_Portal is the single exception: it carries no role dependency and resolves access
      through Scoped_Accessor instead

  - [~] 20.2 Write the non-disclosure property test
    - **Property 26: No declared credential value reaches a page, a log record or an error detail**
    - **Validates: Requirements 20.7, 22.2, 22.3**
    - Extend `tests/test_prop_secret_leakage.py` to the new variables, and assert that every
      first-party declared **name** is renderable by `safe_detail` without raising

- [~] 21. Final checkpoint
  - Run the full suite and confirm it is green: 304 passing plus 1 xfailed before this feature, plus
    everything added above. Ask the user if questions arise.
  - _Requirements: 22.8_

## Notes

- Tasks marked `*` are optional and genuinely deferrable. Every task required to satisfy an
  acceptance criterion is non-optional, which is why most test tasks here are not marked: R22.4 names
  six example tests, R22.5-R22.7 name three property tests, R15.6 and R18.5 require test-suite
  checks of their own, R22.8 requires the whole suite to pass, and the steering document makes tests
  covering a money-logic change non-negotiable.
- The three mandated property tests are 3.6 (R22.6, migration invariance), 12.4 (R22.5, isolation)
  and 11.2 (R22.7, masking bound). Task 12.4 carries the false-negative guard: disjoint generators
  from task 12.3 plus an assertion that affiliate A's own data **is** present, so it cannot pass
  against an empty page.
- Groups 1-16 are Growth_OS-only and have no cross-repository dependency. Group 17 is SaaS-repo work
  and must not be landed in this repository. The enable order is: Growth_OS ingest (group 5) first,
  SaaS triggers (17.1) second, the read-only path (17.2, 17.3, then group 18) third.
- Each correctness property is implemented by exactly one property-based test at
  `@settings(max_examples=100)` or more, `deadline=None` where a database round trip is involved, and
  tagged in its docstring as `Feature: saas-data-integration, Property N: <property text>`.
- Test command, scoped to `tests/` — a bare `pytest -q` walks the vendored product trees and dies
  with 37 collection errors after about 19 minutes:

  ```powershell
  docker run -d --rm --name vqpg -e POSTGRES_USER=growth -e POSTGRES_PASSWORD=growth `
    -e POSTGRES_DB=vqtest -p 5433:5432 postgres:16
  $env:GROWTH_DB_URL='postgresql://growth:growth@127.0.0.1:5433/vqtest'; pytest tests/ -q
  ```

  Use `127.0.0.1`, not `localhost`: a separate Windows PostgreSQL may already hold 5432. **A full run
  takes roughly 20 minutes against PostgreSQL.** If a run is interrupted, recreate the database
  before the next one (`dropdb vqtest && createdb -O growth vqtest`) — from this feature onward
  `migrate.run()` applies all ten SQL files, so an interrupted run leaves a half-migrated database
  and the recreate step stops being optional.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0,  "tasks": ["1.1", "1.2", "1.3", "2.1", "11.1", "16.1"] },
    { "id": 1,  "tasks": ["1.4", "2.2", "2.4", "11.2", "16.2", "16.3"] },
    { "id": 2,  "tasks": ["2.3", "2.5", "3.1", "3.2", "3.3", "3.4"] },
    { "id": 3,  "tasks": ["3.5", "5.1", "6.1", "10.1", "15.2"] },
    { "id": 4,  "tasks": ["3.6", "5.2", "5.4", "6.2", "12.1", "15.1", "16.4"] },
    { "id": 5,  "tasks": ["5.3", "5.5", "5.6", "5.7", "7.1", "9.1", "12.3"] },
    { "id": 6,  "tasks": ["5.8", "5.9", "5.10", "7.2", "9.2", "15.3"] },
    { "id": 7,  "tasks": ["7.3", "7.6", "9.3", "15.4", "15.5", "15.6", "16.6", "16.7"] },
    { "id": 8,  "tasks": ["7.5", "7.7", "9.4", "9.5", "9.6", "12.2", "12.8"] },
    { "id": 9,  "tasks": ["12.4", "12.5", "12.6", "12.7", "12.9", "12.10", "13.1"] },
    { "id": 10, "tasks": ["7.4", "7.8", "12.11", "13.2", "13.3", "13.4", "13.5"] },
    { "id": 11, "tasks": ["10.2", "16.5", "16.8"] },
    { "id": 12, "tasks": ["10.3", "17.1", "17.2", "17.4"] },
    { "id": 13, "tasks": ["17.3", "17.5"] },
    { "id": 14, "tasks": ["18.1"] },
    { "id": 15, "tasks": ["17.6", "18.2", "18.3"] },
    { "id": 16, "tasks": ["18.4", "18.5", "19.1"] },
    { "id": 17, "tasks": ["20.1", "20.2"] }
  ]
}
```
