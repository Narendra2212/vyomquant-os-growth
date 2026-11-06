# Requirements Document

## Introduction

VyomQuant runs two independent systems. Growth_OS (this repository, live at `https://growth.vyomquant.in`)
holds the creator revenue-share programme, the user referral programme, lifecycle email, content and
launch tracking. SaaS_Platform (`github.com/Narendra2212/vyomquant-saas`) is the algorithmic crypto
trading product that actually has the users, the payments and the referral relationships.

Today the two systems do not exchange data. Growth_OS therefore computes commissions from attribution
it inferred itself, while SaaS_Platform holds referral tables that credit nothing: SaaS migration
`027_referral_ledger_currency.sql` records as MONEY-06 that the Razorpay webhook branch declines to
call `process_referral_commission`, and Stripe is deactivated, so SaaS_Platform currently credits no
commission on any payment and settles by hand.

This feature makes SaaS_Platform the source of truth for identity, payment, activation and referral
relationship data, and makes Growth_OS the sole engine for classification, commission, tax and payout.
Data moves by push: Supabase Database Webhooks fire on row change and POST to the existing HMAC-signed
`POST /events` endpoint, so SaaS_Platform needs no new application code. A read-only database path
exists only for backfill and nightly reconciliation, through a dedicated non-superuser role with SELECT
on purpose-built views, following the precedent set by SaaS migration
`047_tenant01_restricted_payment_methods_role.sql`, which records that every SaaS DSN connects as
`postgres` and that `rolsuper` and `rolbypassrls` bypass row-level security unconditionally.

Money, Indian withholding tax and third-party personal data are all in scope, so each guardrail below
is written as a condition a test can check rather than as an intention.

### Out of scope

Sidebar grouping of overlapping products under an "Alternatives" heading, and the deployment of Uptime
Kuma, are handled as separate direct work and are excluded from this specification.

### Normative language

Every acceptance criterion uses **SHALL** as its single normative verb. No other normative verb form
appears in the acceptance criteria.

## Glossary

- **Growth_OS**: The FastAPI and PostgreSQL application in this repository.
- **SaaS_Platform**: The VyomQuant trading product, running on AWS ECS against Supabase PostgreSQL, taking payment through Razorpay.
- **Webhook_Bridge**: The Supabase Database Webhook configuration (`pg_net` row triggers) that POSTs row-change payloads from SaaS_Platform to Event_Ingest.
- **Event_Ingest**: The existing `POST /events` route in `growth_api/app/main.py`, authenticated by an HMAC-SHA256 signature over the raw body using `PRODUCT_WEBHOOK_SECRET`.
- **Event_Store**: The `product_events` table, read by the dashboard, the `/activation/run` nudges, the funnel view and the churn heuristic.
- **Event_Id**: A delivery-stable identifier supplied by Webhook_Bridge, unique per source row change.
- **Readonly_Role**: A dedicated non-superuser PostgreSQL role in SaaS_Platform holding SELECT on Readonly_View and holding no INSERT, UPDATE, DELETE or TRUNCATE privilege on any object.
- **Readonly_View**: A set of SaaS_Platform views that expose only the columns and rows Growth_OS requires, so that column and row restriction is enforced by PostgreSQL rather than by Growth_OS code.
- **Reconciler**: The scheduled Growth_OS job that compares Event_Store and derived Growth_OS rows against Readonly_View and reports divergence.
- **Backfill**: A one-off Growth_OS job that loads historical SaaS_Platform rows through Readonly_View.
- **Money_Amount**: A monetary value represented as a pair of a signed 64-bit integer count of minor units and a three-letter ISO 4217 currency code.
- **Minor_Unit_Exponent**: The ISO 4217 decimal exponent for a currency, for example 2 for INR and USD, 0 for JPY, 3 for BHD.
- **Settlement_Currency**: The single currency in which Growth_OS creates payouts and evaluates tax thresholds, configured by `PAYOUT_SETTLEMENT_CURRENCY` and defaulting to INR.
- **Fx_Rate_Record**: The exchange rate, rate source identifier and rate observation timestamp stored on a commission when the source currency differs from Settlement_Currency.
- **Referrer_Classifier**: The Growth_OS component that decides whether a referrer sourced from SaaS_Platform is a Creator_Referrer or a User_Referrer.
- **Creator_Referrer**: A referrer confirmed by Link_Registry to correspond to a row in the Growth_OS `affiliates` table.
- **User_Referrer**: A referrer with no confirmed Link_Registry entry, paid the flat User_Referrer_Rate.
- **User_Referrer_Rate**: The flat percentage applied to a User_Referrer, configured by `REF_USER_RATE_PCT` and defaulting to 20.
- **Link_Registry**: The Growth_OS store of confirmed links between an `affiliates` row and a SaaS_Platform account identifier.
- **Unmatched_Queue**: The Growth_OS admin review surface listing referrers sourced from SaaS_Platform that have no confirmed Link_Registry entry.
- **Commission_Engine**: The Growth_OS component in `affiliates.py` and `referrals.py` that creates, holds, clawsback and finalises commission rows.
- **Payout_Engine**: The Growth_OS component that aggregates payable commissions into `payouts` rows, deducts TDS and records settlement references.
- **TDS**: Indian withholding tax under Section 194H, deducted by Growth_OS at `TDS_RATE` once an affiliate's financial-year gross crosses `TDS_THRESHOLD_INR`.
- **Creator_Portal**: The token-addressed creator surface at `GET /p/{token}` in `affiliates.py`.
- **Creator_Token**: The 192-bit `secrets.token_urlsafe(24)` value in `affiliates.token` that addresses Creator_Portal and the contract page.
- **Token_Manager**: The Growth_OS component that issues, rotates and revokes a Creator_Token.
- **Scoped_Accessor**: The single Growth_OS code path through which every Creator_Portal data read passes, which resolves a Creator_Token to one affiliate identifier and applies that identifier as a predicate to every query it issues.
- **Email_Mask**: The Growth_OS function that renders a referred user's email address with the local part reduced to its first character followed by a fixed replacement run, retaining the domain.
- **CRM_Sync**: The Growth_OS component that propagates name, email and subscription state into Twenty CRM.
- **Error_Bridge**: The Growth_OS component that lists and resolves issues held in the shared Sentry project.
- **Shared_Sentry_Project**: The single Sentry project receiving errors from both SaaS_Platform and Growth_OS.
- **Product_Registry**: The static product declaration and validation module `growth_api/app/registry.py`.
- **Role_Rank**: The strict Growth_OS role hierarchy `{"viewer": 1, "editor": 2, "admin": 3, "owner": 4}` in `auth.py`, evaluated as `rank >= needed`.

## Requirements

### Requirement 1: Push-based delivery of SaaS row changes

**User Story:** As the founder, I want SaaS_Platform data to arrive in Growth_OS automatically on change, so that no part of the growth system depends on manual data entry.

#### Acceptance Criteria

1. WHEN a tracked SaaS_Platform row is inserted or updated, THE Webhook_Bridge SHALL POST a row-change payload to Event_Ingest.
2. THE Webhook_Bridge SHALL sign each payload with an HMAC-SHA256 digest of the raw request body keyed by `PRODUCT_WEBHOOK_SECRET`, supplied in the `X-Signature` header.
3. IF the supplied signature does not match the digest Growth_OS computes over the raw body, THEN THE Event_Ingest SHALL reject the request with HTTP status 401 and SHALL leave Event_Store unchanged.
4. WHEN Event_Ingest accepts a payload of at most 64 kibibytes, THE Event_Ingest SHALL commit the Event_Store row before returning a response, and SHALL return that response within 2000 milliseconds.
5. THE Webhook_Bridge SHALL be configured by SQL and Supabase configuration alone, and SHALL require no change to SaaS_Platform application code.
6. THE Webhook_Bridge SHALL cover row changes in `profiles`, `referral_relationships`, `referral_codes`, `referral_commissions` and the SaaS_Platform payment and subscription tables.

### Requirement 2: Event vocabulary and payload contract

**User Story:** As the founder, I want each SaaS_Platform change expressed as a named event with a documented payload, so that existing dashboard, funnel, nudge and commission logic can consume it without reinterpretation.

#### Acceptance Criteria

1. THE Event_Ingest SHALL accept the five existing event names `signed_up`, `backtest_run`, `paper_deployed`, `subscribed` and `cancelled` with unchanged meaning.
2. THE Event_Ingest SHALL accept the event names `payment_succeeded`, `refunded`, `trial_started`, `trial_ended`, `referral_linked`, `plan_changed` and `last_active`.
3. WHEN a `payment_succeeded` event arrives, THE Event_Ingest SHALL require a payment identifier, a Money_Amount, a plan identifier and a payment timestamp, and SHALL reject the event with HTTP status 422 when any of those four values is absent.
4. WHEN a `refunded` event arrives, THE Event_Ingest SHALL require the payment identifier of the refunded payment and a refund timestamp.
5. WHEN a `signed_up` event arrives, THE Event_Ingest SHALL accept an optional referral code, an optional referrer account identifier and an optional attribution timestamp, and SHALL record each supplied value in Event_Store.
6. WHEN a `referral_linked` event arrives, THE Event_Ingest SHALL record the referrer account identifier, the referred account identifier, the referral code and the relationship creation timestamp sourced from `referral_relationships`.
7. IF an event name outside the set named in criteria 1 and 2 arrives, THEN THE Event_Ingest SHALL record the event in Event_Store and SHALL return HTTP status 202 without triggering commission logic.
8. THE Event_Ingest SHALL reject an event whose currency code is absent or is not a three-letter ISO 4217 code with HTTP status 422.

### Requirement 3: Duplicate and out-of-order delivery tolerance

**User Story:** As the founder, I want repeated or late webhook deliveries to leave the money unchanged, so that a retrying bridge cannot pay a creator twice.

#### Acceptance Criteria

1. THE Webhook_Bridge SHALL supply an Event_Id on every payload.
2. WHEN a payload carrying an Event_Id already present in Event_Store arrives, THE Event_Ingest SHALL retain the single existing Event_Store row and SHALL return HTTP status 200.
3. FOR ALL sequences of deliveries of one `payment_succeeded` event, THE Commission_Engine SHALL hold at most one commission row for that payment identifier with status in `pending`, `payable` or `paid`.
4. IF a `refunded` event arrives for a payment identifier with no matching `payments` row, THEN THE Commission_Engine SHALL record the refund as deferred and SHALL apply the refund when the matching `payment_succeeded` event arrives.
5. IF a `payment_succeeded` event arrives for an account with no recorded referral relationship, THEN THE Commission_Engine SHALL record the payment and SHALL create a commission row when a later `referral_linked` event supplies a relationship whose creation timestamp precedes the payment timestamp.
6. WHEN Event_Ingest rejects a payload for a reason other than signature failure, THE Event_Ingest SHALL record the rejected payload and the rejection reason in a dead-letter store readable by an admin.

### Requirement 4: Database-enforced read-only access path

**User Story:** As the founder, I want the secondary database path to be incapable of writing to SaaS_Platform or of reading columns it does not need, so that a mistake in Growth_OS cannot damage or over-expose product data.

#### Acceptance Criteria

1. THE Readonly_Role SHALL be a PostgreSQL role with `rolsuper` false and `rolbypassrls` false.
2. THE Readonly_Role SHALL hold SELECT on Readonly_View and SHALL hold no INSERT, UPDATE, DELETE or TRUNCATE privilege on any SaaS_Platform object.
3. THE Readonly_View SHALL expose only the columns required by Requirement 5, Requirement 8 and Requirement 19.
4. WHEN Growth_OS connects to SaaS_Platform for Backfill or for Reconciler, THE Growth_OS SHALL connect as Readonly_Role using the DSN in `SAAS_READONLY_DSN`.
5. IF a Growth_OS query issued as Readonly_Role attempts a write or references a table outside Readonly_View, THEN THE SaaS_Platform SHALL reject the query, and THE Growth_OS SHALL record the rejection and SHALL continue processing remaining work.
6. THE Readonly_Role SHALL be created by a numbered, idempotent SaaS_Platform migration that follows the pattern established by `047_tenant01_restricted_payment_methods_role.sql`.

### Requirement 5: Backfill and nightly reconciliation

**User Story:** As the founder, I want historical data loaded once and divergence reported every night, so that a missed webhook becomes visible instead of becoming a quiet underpayment.

#### Acceptance Criteria

1. WHEN an admin starts Backfill for a bounded date range, THE Backfill SHALL read SaaS_Platform rows through Readonly_View and SHALL write the corresponding Event_Store rows.
2. FOR ALL Backfill runs over the same date range, THE Backfill SHALL leave the Event_Store row count for that range unchanged after the first run.
3. WHEN the scheduled Reconciler run begins, THE Reconciler SHALL compare account count, payment count, payment Money_Amount totals by currency, refund count and referral relationship count between Readonly_View and Growth_OS for a bounded date range.
4. WHEN Reconciler finds a divergence, THE Reconciler SHALL record one divergence row per differing measure, carrying the measure name, the SaaS_Platform value, the Growth_OS value and the range examined.
5. WHILE unresolved divergence rows exist, THE Growth_OS admin dashboard SHALL display the count of unresolved divergence rows.
6. THE Reconciler SHALL record the observed delivery lag between the SaaS_Platform row timestamp and the Event_Store ingest timestamp for the rows it examines.
7. THE Reconciler SHALL leave `payments`, `commissions` and `payouts` rows unchanged, and SHALL report divergence for an admin to act on.

### Requirement 6: Multi-currency money representation

**User Story:** As the founder, I want every monetary value to carry its own currency, so that USD-denominated SaaS revenue and INR payouts can coexist without a silent unit error.

#### Acceptance Criteria

1. THE Money_Store SHALL represent each monetary value as a Money_Amount.
2. THE Money_Store SHALL hold a Money_Amount for every monetary value in `payments`, `commissions` and `payouts`.
3. THE Money_Store SHALL reject a Money_Amount whose currency code is not a three-letter ISO 4217 code.
4. WHEN Growth_OS converts a Money_Amount to display text, THE Money_Store SHALL apply the Minor_Unit_Exponent of the recorded currency.
5. FOR ALL Money_Amount values, converting to display text and parsing that text back SHALL produce the original minor-unit integer and the original currency code.
6. WHEN a commission is created from a payment whose currency differs from Settlement_Currency, THE Commission_Engine SHALL store the source Money_Amount, the Settlement_Currency Money_Amount and the Fx_Rate_Record used.
7. THE Payout_Engine SHALL create payouts denominated in Settlement_Currency, and SHALL evaluate `AFF_MIN_PAYOUT_INR` and `TDS_THRESHOLD_INR` against Settlement_Currency amounts.
8. WHEN Growth_OS displays a Money_Amount, THE Growth_OS SHALL display the currency code or symbol alongside the number.

### Requirement 7: Migration of existing money rows

**User Story:** As the founder, I want the existing INR rows carried into the multi-currency representation without altering any recorded amount, so that live creator balances survive the change.

#### Acceptance Criteria

1. THE Money_Migration SHALL be a new numbered, idempotent file in `growth_api/app/sql/`.
2. WHEN Money_Migration runs against a database holding existing `payments`, `commissions` and `payouts` rows, THE Money_Migration SHALL set the currency of every migrated row to INR.
3. WHEN Money_Migration converts an existing `NUMERIC(12,2)` rupee value, THE Money_Migration SHALL set the minor-unit integer to that value multiplied by 100, rounded half-up to an integer.
4. FOR ALL repeated applications of Money_Migration, THE Money_Migration SHALL leave every migrated minor-unit integer equal to the value produced by the first application.
5. THE Money_Migration SHALL leave the meaning of every previously applied file in `growth_api/app/sql/` unchanged.
6. WHEN Money_Migration completes, THE `affiliate_stats` view SHALL report pending, payable and paid-out totals from the migrated Money_Amount columns.
7. FOR ALL rows in `payments`, `commissions` and `payouts` before migration, THE Money_Migration SHALL produce a migrated Settlement_Currency total equal to the pre-migration total.

### Requirement 8: Referrer classification

**User Story:** As the founder, I want each SaaS_Platform referrer classified as a creator or an ordinary user, so that creators receive their contracted tiered rate and everyone else receives the flat user rate.

#### Acceptance Criteria

1. THE Referrer_Classifier SHALL source every referral relationship from SaaS_Platform `referral_relationships`.
2. WHERE Link_Registry holds a confirmed link for a referrer, THE Referrer_Classifier SHALL classify that referrer as a Creator_Referrer.
3. WHERE Link_Registry holds no confirmed link for a referrer, THE Referrer_Classifier SHALL classify that referrer as a User_Referrer.
4. WHEN Commission_Engine creates a commission for a Creator_Referrer whose `affiliates.rate_override` holds a value, THE Commission_Engine SHALL apply that override percentage.
5. WHEN Commission_Engine creates a commission for a Creator_Referrer whose `affiliates.rate_override` is absent, THE Commission_Engine SHALL apply the `AFF_TIERS` rate for that affiliate's active paid user count.
6. WHEN Commission_Engine creates a commission for a User_Referrer, THE Commission_Engine SHALL apply User_Referrer_Rate.
7. THE Referrer_Classifier SHALL classify a person holding both an `affiliates` row and an ordinary SaaS_Platform account as a Creator_Referrer for every referral attributed to that person.
8. WHEN the classification of a referrer changes, THE Growth_OS SHALL record the previous classification, the new classification, the actor and the timestamp.

### Requirement 9: Creator to SaaS account linking

**User Story:** As a creator who applied with one email address and holds a product account under another, I want an explicit link between the two, so that my referrals are paid at my contracted creator rate instead of the flat user rate.

#### Acceptance Criteria

1. THE Link_Registry SHALL treat a link as confirmed only when a creator has confirmed the link through Creator_Portal or an admin has confirmed the link through the Growth_OS admin area.
2. THE Link_Registry SHALL treat an email address match between `affiliates.email` and a SaaS_Platform account as a proposed link rather than a confirmed link.
3. WHEN a referral relationship arrives whose referrer has no confirmed Link_Registry entry, THE Growth_OS SHALL add that referrer to Unmatched_Queue.
4. WHILE a referrer remains in Unmatched_Queue, THE Commission_Engine SHALL classify that referrer as a User_Referrer and SHALL record the commission as provisional.
5. WHEN an admin or a creator confirms a link for a referrer holding provisional commissions, THE Commission_Engine SHALL recompute those commissions at the Creator_Referrer rate and SHALL record one adjustment row per recomputed commission.
6. THE Link_Registry SHALL hold at most one confirmed SaaS_Platform account identifier per `affiliates` row, and at most one `affiliates` row per confirmed SaaS_Platform account identifier.
7. THE Unmatched_Queue SHALL display the referrer account identifier, the referral code, the count of referred accounts, the provisional commission total and any proposed link.
8. WHEN a creator confirms a link through Creator_Portal, THE Link_Registry SHALL record the Creator_Token used, the confirmation timestamp and a hash of the request source address.
9. THE Unmatched_Queue SHALL require a signed-in user holding Role_Rank `admin` or above for any confirmation action.

### Requirement 10: Growth_OS as the sole commission engine

**User Story:** As the founder, I want one system computing commission, so that the two referral ledgers cannot disagree and the double-commission class of defect recorded in SaaS migration `024_remediate_referral_double_commission.sql` cannot recur.

#### Acceptance Criteria

1. THE Commission_Engine SHALL hold the only commission calculation in the combined system.
2. THE Growth_OS SHALL treat SaaS_Platform `referral_commissions`, `referral_wallets` and `referral_payouts` as read-only inputs and SHALL compute its own commission rows.
3. FOR ALL payment identifiers, THE Commission_Engine SHALL hold at most one commission row with status in `pending`, `payable` or `paid`.
4. WHEN a payment arrives for an account whose referral relationship was created after the account's first non-refunded payment, THE Commission_Engine SHALL record the commission with status `flagged` and SHALL add the commission to an admin review surface.
5. WHEN a payment arrives more than `AFF_RECURRING_MONTHS` months after the account's first non-refunded payment, THE Commission_Engine SHALL record the payment and SHALL create no commission row.
6. IF the referrer account identifier equals the paying account identifier, THEN THE Commission_Engine SHALL record the relationship with status `rejected` and reason `self-referral`, and SHALL create no commission row.
7. WHEN Growth_OS computes a commission, THE Commission_Engine SHALL store the rate applied, the base Money_Amount and the resulting Money_Amount on the commission row.

### Requirement 11: Refunds and clawback

**User Story:** As the founder, I want refunded revenue to reverse the commission it created, so that creators are not paid on money the business returned.

#### Acceptance Criteria

1. WHEN a `refunded` event arrives for a payment holding a commission with status `pending` or `payable` and no payout, THE Commission_Engine SHALL set that commission status to `clawed_back`.
2. WHEN a `refunded` event arrives for a payment holding a commission with status `paid`, THE Commission_Engine SHALL create one adjustment row carrying the negated commission Money_Amount.
3. FOR ALL repeated deliveries of one `refunded` event, THE Commission_Engine SHALL hold at most one adjustment row for that payment identifier.
4. WHILE a commission is younger than `AFF_HOLD_DAYS` days, THE Payout_Engine SHALL retain that commission at status `pending`.
5. WHEN the Payout_Engine run begins, THE Payout_Engine SHALL promote to `payable` only commissions older than `AFF_HOLD_DAYS` days whose payment holds no refund timestamp.
6. WHEN a `refunded` event arrives for a payment holding a user referral reward with status `pending` or `ready`, THE Commission_Engine SHALL set that reward status to `void`.

### Requirement 12: Tax and payout management in Growth_OS

**User Story:** As the founder, I want every payout computed, taxed and recorded in Growth_OS, so that Section 194H deduction and its audit trail live in one place even while transfers are made by hand.

#### Acceptance Criteria

1. THE Payout_Engine SHALL create payout rows in Growth_OS for both Creator_Referrer and User_Referrer populations.
2. WHEN an affiliate's financial-year gross payout total plus the current gross crosses `TDS_THRESHOLD_INR`, THE Payout_Engine SHALL deduct TDS at `TDS_RATE` from the current gross.
3. WHEN an affiliate's financial-year gross payout total plus the current gross remains at or below `TDS_THRESHOLD_INR`, THE Payout_Engine SHALL record a TDS amount of zero.
4. THE Payout_Engine SHALL create at most one payout row per affiliate and period.
5. IF an affiliate's `pan_provided` is false, THEN THE Payout_Engine SHALL create the payout row with status `held` and SHALL record the reason as a missing PAN.
6. IF an affiliate holds no recorded payout method, THEN THE Payout_Engine SHALL create the payout row with status `held` and SHALL record the reason as a missing payout method.
7. WHEN an admin records a settlement reference for a payout, THE Payout_Engine SHALL set the payout status to `paid` and SHALL record the reference, the settlement timestamp and the acting user identifier.
8. THE Payout_Engine SHALL require a signed-in user holding Role_Rank `admin` or above for any payout status change.
9. WHEN the Payout_Engine creates a payout, THE Payout_Engine SHALL record a statement listing gross, TDS and net for the period.

### Requirement 13: Attribution authority moves to SaaS_Platform

**User Story:** As the founder, I want SaaS_Platform `referral_relationships` to decide who referred whom, so that attribution rests on a product record rather than on a cookie Growth_OS happened to observe.

#### Acceptance Criteria

1. THE Growth_OS SHALL treat SaaS_Platform `referral_relationships` as the authoritative record of which referrer earns on which account.
2. THE Growth_OS SHALL derive commission eligibility from the SaaS_Platform relationship record rather than from a Growth_OS click record.
3. THE Growth_OS SHALL retain `GET /r/{code}` and SHALL record each visit in `clicks` for click analytics.
4. THE Creator_Portal and the Growth_OS admin area SHALL present `clicks` data as click and content analytics, and SHALL derive no commission from `clicks` data.
5. THE `AFF_COOKIE_DAYS` setting SHALL stop gating commission eligibility, and SHALL govern only the time window within which a `clicks` row may be associated with a signup for analytics labelling.
6. THE Growth_OS SHALL retire the `no matching click within window` attribution flag reason, and SHALL retain the self-referral and disposable-domain checks.
7. WHEN a signup event arrives carrying a referral code with no corresponding SaaS_Platform relationship record, THE Growth_OS SHALL record the signup and SHALL create no commission-bearing attribution.

### Requirement 14: Creator transparency portal

**User Story:** As a creator, I want per-referral and per-commission detail on my dashboard, so that I can check the total you pay me against the referrals that produced it.

#### Acceptance Criteria

1. THE Creator_Portal SHALL retain the existing link, click, signup, paid-user, rate, pending, payable, paid-out, clicks-by-content and payout displays.
2. THE Creator_Portal SHALL display one row per referred account carrying the masked email address, the signup date, the current plan and the commission total for that account.
3. THE Creator_Portal SHALL display one row per commission carrying the commission date, the base Money_Amount, the rate applied, the resulting Money_Amount and the commission status.
4. WHERE a commission carries an Fx_Rate_Record, THE Creator_Portal SHALL display the source Money_Amount, the Settlement_Currency Money_Amount and the rate applied.
5. THE Creator_Portal SHALL display, for each payout, the commissions that payout settled.
6. THE Creator_Portal SHALL derive every displayed claim about VyomQuant from `growth_api/app/data/product_facts.json`.
7. THE Creator_Portal SHALL display no profit, return or win-rate figure.

### Requirement 15: Creator row isolation

**User Story:** As the founder, I want a creator's page to be structurally incapable of showing another creator's data, so that opening the portal to per-referral detail does not become a data leak.

#### Acceptance Criteria

1. THE Creator_Portal SHALL read every displayed value through Scoped_Accessor.
2. THE Scoped_Accessor SHALL resolve a Creator_Token to exactly one affiliate identifier before issuing any query.
3. THE Scoped_Accessor SHALL apply the resolved affiliate identifier as a predicate to every query it issues.
4. FOR ALL pairs of distinct affiliates holding referral, commission and payout data, THE Creator_Portal page rendered for the first affiliate's Creator_Token SHALL contain no value drawn from the second affiliate's rows.
5. IF a Creator_Token does not resolve to an affiliate, THEN THE Creator_Portal SHALL respond with HTTP status 404 and SHALL render no data.
6. THE Growth_OS SHALL hold exactly one Scoped_Accessor code path, and the Growth_OS test suite SHALL check that Creator_Portal issues no database query outside Scoped_Accessor.
7. THE Growth_OS SHALL record PostgreSQL row-level security on creator-readable tables as a documented upgrade path, with Scoped_Accessor as the enforcement mechanism in this feature.

### Requirement 16: Creator token lifecycle

**User Story:** As the founder, I want to rotate and revoke a creator's token, so that a leaked dashboard link can be withdrawn.

#### Acceptance Criteria

1. WHEN an admin rotates a Creator_Token, THE Token_Manager SHALL issue a new token of at least 192 bits of entropy and SHALL set the previous token to revoked in the same transaction.
2. WHEN a request presents a revoked Creator_Token, THE Creator_Portal SHALL respond with HTTP status 404 and SHALL render no data.
3. WHEN an admin revokes a Creator_Token, THE Token_Manager SHALL record the acting user identifier, the reason and the revocation timestamp.
4. WHEN Token_Manager rotates a Creator_Token, THE Growth_OS SHALL queue a message to the creator carrying the new portal link through the existing draft and approval path.
5. THE Token_Manager SHALL apply no fixed-calendar expiry to a Creator_Token, so that a creator retains access to earnings statements for as long as the creator holds a programme relationship.
6. WHEN an affiliate status becomes `terminated` or `declined`, THE Token_Manager SHALL revoke every Creator_Token held by that affiliate.
7. WHILE an affiliate status is in `invited`, `active` or `paused`, THE Creator_Portal SHALL accept that affiliate's current Creator_Token.
8. THE Token_Manager SHALL require a signed-in user holding Role_Rank `admin` or above for a rotation or a revocation.

### Requirement 17: Referred-user personal data masking

**User Story:** As a paying VyomQuant user, I want my email address withheld from the creator who referred me, so that a referral link does not hand a third party my contact details.

#### Acceptance Criteria

1. WHEN Creator_Portal displays a referred user's email address, THE Email_Mask SHALL render the local part as its first character followed by a fixed replacement run, and SHALL retain the domain.
2. FOR ALL email addresses, THE Email_Mask output SHALL contain at most the first character of the local part of the input.
3. FOR ALL email addresses whose local part holds a single character, THE Email_Mask SHALL produce an output of the same form as for a longer local part.
4. THE Creator_Portal SHALL display, for each referred account, the masked email address, the signup date, the plan and the commission total.
5. THE Creator_Portal SHALL display no referred user's full email address, telephone number, payment instrument detail or account credential.
6. WHEN an admin views the Growth_OS admin area, THE Growth_OS SHALL display the unmasked email address to a signed-in user holding Role_Rank `admin` or above.

### Requirement 18: Role model left unchanged

**User Story:** As the founder, I want creator access to stay outside Role_Rank, so that adding a creator surface does not disturb registry validation, sidebar filtering or the signed-in role hierarchy.

#### Acceptance Criteria

1. THE Growth_OS SHALL hold Role_Rank with exactly the four entries `viewer`, `editor`, `admin` and `owner`.
2. THE Growth_OS SHALL authenticate Creator_Portal access by Creator_Token alone, and SHALL create no Growth_OS session for a creator.
3. THE Product_Registry SHALL continue to record a minimum role of `admin` or above for every product route.
4. THE Growth_OS SHALL require a signed-in user holding the route's recorded minimum Role_Rank for every admin page and every form handler added by this feature.
5. THE Growth_OS test suite SHALL check that every route added by this feature either carries a role dependency or resolves access through Scoped_Accessor.

### Requirement 19: Twenty CRM synchronisation

**User Story:** As the founder, I want name, email and subscription state to track SaaS_Platform changes in Twenty CRM, so that the CRM reflects the product without manual upkeep.

#### Acceptance Criteria

1. WHEN a SaaS_Platform `profiles` row change arrives at Event_Ingest, THE CRM_Sync SHALL upsert the corresponding Twenty CRM person record carrying name and email.
2. WHEN a subscription state change arrives at Event_Ingest, THE CRM_Sync SHALL update the subscription state field on the corresponding Twenty CRM person record.
3. THE CRM_Sync SHALL key each Twenty CRM person record on the lower-cased email address.
4. FOR ALL repeated deliveries of one profile change, THE CRM_Sync SHALL leave at most one Twenty CRM person record for that email address.
5. IF the Twenty CRM API rejects a synchronisation call, THEN THE CRM_Sync SHALL retry with bounded exponential backoff up to a configured attempt limit and SHALL record the final outcome.
6. WHEN the attempt limit is reached, THE CRM_Sync SHALL record the failure in the dead-letter store named in Requirement 3 and SHALL continue processing remaining records.
7. THE CRM_Sync SHALL send no message to any person, and SHALL write only record fields.

### Requirement 20: Error tracking readable inside Growth_OS

**User Story:** As the founder, I want to read and resolve errors from both systems inside Growth_OS, so that I do not need to open a second tool to run the business.

#### Acceptance Criteria

1. THE SaaS_Platform and THE Growth_OS SHALL report errors to Shared_Sentry_Project.
2. THE Product_Registry SHALL declare Sentry as a product whose origin is external and whose deployment adds no container and no memory footprint to the Growth_OS host.
3. THE Product_Registry SHALL record the backlog rationale that self-hosting Sentry is impossible on the current host, which holds 2 cores and 1.9 gibibytes of memory against Sentry's 4-core and 16-gibibyte requirement.
4. THE Error_Bridge SHALL list unresolved Shared_Sentry_Project issues inside Growth_OS, carrying the issue title, the originating system, the event count, the first-seen timestamp and the last-seen timestamp.
5. WHEN an admin resolves an issue inside Growth_OS, THE Error_Bridge SHALL set that issue to resolved in Shared_Sentry_Project and SHALL record the acting user identifier.
6. THE Error_Bridge SHALL authenticate to Sentry with a token holding issue read and issue write scope, read from a named environment variable.
7. THE Growth_OS SHALL redact the Sentry token from every page, log line and error message, consistent with the existing secret-redaction behaviour in `safe.py`.
8. THE Product_Registry SHALL record GlitchTip as withdrawn in favour of Sentry, and THE Product_Registry validation SHALL pass with the resulting roster and overlap census.
9. THE Growth_OS SHALL require a signed-in user holding Role_Rank `admin` or above for the Error_Bridge pages and actions.

### Requirement 21: Additional data required from SaaS_Platform

**User Story:** As the founder, I want the specific fields that existing Growth_OS logic needs but cannot currently see, so that live features stop running on guesses.

#### Acceptance Criteria

1. THE Event_Ingest SHALL accept a refund timestamp per payment, because `payments.refunded_at` and the `AFF_HOLD_DAYS` gate decide whether a commission becomes payable.
2. THE Event_Ingest SHALL accept the activation milestones `backtest_run` and `paper_deployed`, because the live `/activation/run` job selects nudge audiences from those two events.
3. THE Event_Ingest SHALL accept plan, Money_Amount and currency per payment, because Commission_Engine computes the commission base from those values.
4. THE Event_Ingest SHALL accept the attribution timestamp and the referral code recorded at signup, because Commission_Engine ties a signup to one code.
5. THE Event_Ingest SHALL accept trial start and trial end timestamps, because Growth_OS lifecycle messaging depends on trial state.
6. THE Event_Ingest SHALL accept a last-active timestamp, replacing the current ten-day event-absence churn heuristic in `NUDGE_SQL`.
7. THE Growth_OS SHALL hold a creator PAN indicator and a creator payout method, because Section 194H deduction precedes a first payout.
8. THE Growth_OS SHALL source the creator PAN indicator and payout method from the Growth_OS admin area, and SHALL source no PAN value from SaaS_Platform.

### Requirement 22: Configuration, secrets and test coverage

**User Story:** As the founder, I want this feature's settings and tests to meet the standard already set in this repository, so that the money logic stays covered and no credential leaks.

#### Acceptance Criteria

1. THE Growth_OS SHALL read every new setting from a named environment variable declared in `.env.example` with a safe default or an empty value.
2. THE Growth_OS SHALL add `SAAS_READONLY_DSN`, `PAYOUT_SETTLEMENT_CURRENCY`, `REF_USER_RATE_PCT`, the Sentry token variable and the Fx rate source variable to the secret-redaction set in `safe.py`.
3. THE Growth_OS SHALL commit no secret value, and SHALL print no secret value to a page, a log line or an error message.
4. THE Growth_OS test suite SHALL hold tests covering commission creation, duplicate payment delivery, refund clawback, clawback after payout, TDS threshold crossing and multi-currency commission computation.
5. THE Growth_OS test suite SHALL hold a property-based test asserting the isolation stated in Requirement 15 criterion 4.
6. THE Growth_OS test suite SHALL hold a property-based test asserting the migration invariance stated in Requirement 7 criterion 4.
7. THE Growth_OS test suite SHALL hold a property-based test asserting the masking bound stated in Requirement 17 criterion 2.
8. WHEN the test suite runs against a PostgreSQL instance, THE Growth_OS SHALL pass every test in `tests/`.
9. THE Growth_OS SHALL place every schema change introduced by this feature in a new numbered, idempotent file in `growth_api/app/sql/`.
