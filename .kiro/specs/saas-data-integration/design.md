# Design Document

## Overview

This feature makes SaaS_Platform the source of truth for identity, payment, activation and
referral-relationship data, and makes Growth_OS the sole engine for classification, commission,
tax and payout. Nothing about the shape of the two systems changes: SaaS_Platform keeps taking
payments through Razorpay on AWS ECS against Supabase PostgreSQL, Growth_OS keeps being a FastAPI
application against its own PostgreSQL, and the only new coupling is a one-way push of row
changes plus a read-only pull path for backfill and reconciliation.

Four decisions were settled before this document and are treated as given:

| Decision | Settled as |
| --- | --- |
| Sentry's Integration_Tier | `native`. Tier describes integration depth, not hosting location, and `_LINKED_FORBIDDEN = ("route", "read_actions", "write_actions")` makes `linked` structurally unable to carry the page and actions R20.4 and R20.5 require. Chatwoot and listmonk are already `native` against external origins. |
| GlitchTip | Recorded as withdrawn in favour of Sentry, kept as a Tier_Declared entry so the overlap census still records the duplication that existed. |
| Settlement_Currency | Section 194H is Indian law, so its threshold is inherently INR. A mixed-currency bag has no well-defined threshold and per-currency thresholds would make the financial-year TDS calculation incoherent. Each commission carries the source Money_Amount, the Settlement_Currency Money_Amount and an Fx_Rate_Record; payouts exist only in Settlement_Currency. |
| Scheduling | n8n, not cron. `scripts/growth_crontab` retains only the S3 backup upload, and `main.py` already states the division: "n8n schedules and triggers; this service holds the logic." The Reconciler is therefore an n8n workflow calling a Growth_OS endpoint. |

The design is organised around one rule that recurs in almost every section: **make the invariant
structural where a database constraint or an import direction can carry it, and only then write
code to uphold it.** Three examples, each developed below:

- One live commission per payment (R10.3) becomes a partial unique index, not a guard in Python,
  because `on_payment` already returns early on a duplicate and that guard did not stop the
  `UNIQUE (payment_id, status)` constraint from permitting three live rows.
- Creator row isolation (R15) becomes an import boundary: the module that renders Creator_Portal
  does not import `db`, so it cannot issue a query at all, scoped or otherwise.
- At most one Twenty CRM person per email (R19.4) becomes a Growth_OS primary key, because a
  remote lookup-then-create is a race no amount of care in the client removes.

### What does not change

Role_Rank keeps its four entries and creators stay outside it (R18). The compliance gate and the
draft-plus-approval path stay in front of every outbound message; the two places this feature
queues a message (a rotated portal link, a payout statement) both go through `save_draft`. The
`clicks` table survives as click analytics and stops gating money (R13). No file in
`growth_api/app/sql/` numbered 001-004 is edited.

## Architecture

### The two data paths

```mermaid
flowchart LR
  subgraph SaaS["SaaS_Platform — github.com/Narendra2212/vyomquant-saas"]
    T[(profiles, payments, subscriptions,
    referral_relationships,
    referral_codes,
    referral_commissions)]
    TR[["row triggers:
    growth_os.emit_event()
    pgcrypto hmac + pg_net"]]
    RV[["Readonly_View
    (SELECT-only views)"]]
    T --> TR
    T --> RV
  end

  subgraph GOS["Growth_OS — this repository"]
    EI["Event_Ingest
    POST /events"]
    ES[("Event_Store
    product_events")]
    DL[("ingest_dead_letters")]
    CE["Commission_Engine
    affiliates.py / referrals.py"]
    PE["Payout_Engine"]
    RC["Reconciler
    POST /saas/reconcile"]
    BF["Backfill
    POST /saas/backfill"]
    CS["CRM_Sync"]
    SA["Scoped_Accessor
    scope.py"]
    PT["Creator_Portal
    portal.py"]
    EB["Error_Bridge
    errors.py"]
  end

  N8N["n8n (scheduler only)"]
  TW["Twenty CRM"]
  SE["Shared_Sentry_Project"]
  FX["FX rate source"]

  TR -- "HMAC-signed POST" --> EI
  EI --> ES
  EI -. "rejected payload" .-> DL
  ES --> CE --> PE
  CE --> FX
  EI --> CS --> TW
  RV -- "SELECT as Readonly_Role" --> RC
  RV -- "SELECT as Readonly_Role" --> BF
  BF --> ES
  N8N -- "schedule" --> RC
  N8N -- "schedule" --> PE
  SA --> PT
  EB <--> SE
```

The push path is the normal one and carries money. The pull path reads only and writes nothing to
SaaS_Platform; it exists so a missed webhook becomes a visible divergence row rather than a quiet
underpayment (R5.4, R5.7).

**Alternative considered: pull-only, polling `Readonly_View` on a schedule.** It needs no SaaS-side
SQL at all, which is attractive. It lost on latency and on R21.6: lifecycle nudges and the churn
heuristic want a last-active timestamp promptly, and a poll interval short enough to feel live would
hammer a database whose every DSN connects as `postgres`. Pull is kept for exactly the job it is
good at — comparing two totals over a bounded range.

### Deliverables by repository, and the ordering constraint

Two repositories are involved and the work cannot be interleaved freely.

| Artefact | Repository | Depends on |
| --- | --- | --- |
| `Readonly_Role` migration, modelled on `047_tenant01_restricted_payment_methods_role.sql` | SaaS repo | — |
| `Readonly_View` definitions | SaaS repo | the role migration |
| `growth_os.emit_event()` plpgsql function + per-table row triggers (pg_net, pgcrypto) | SaaS repo | `PRODUCT_WEBHOOK_SECRET` present in Supabase Vault |
| Event_Ingest vocabulary, Event_Id, dead-letter store | this repo | — |
| Money_Amount representation and migration | this repo | — |
| Commission, classification, link, token, portal, CRM and error work | this repo | the above |
| Backfill and Reconciler endpoints | this repo | `SAAS_READONLY_DSN` reachable |
| n8n workflow JSON in `n8n/workflows/`, generated by `scripts/build_workflows.py` | this repo | the endpoints exist |

**Ordering constraint.** The SaaS side must be in place before Growth_OS can ingest or reconcile.
Concretely: the `Readonly_Role` migration and the `Readonly_View` definitions must be applied, and
the triggers must be installed and firing, before the Backfill or Reconciler endpoints can return
anything but a configuration failure. Growth_OS work that does not touch SaaS_Platform — the money
representation, the commission integrity indexes, the portal, the masking, the registry change —
has no such dependency and can land first. The design keeps that split deliberate so the two
repositories are never both half-changed around the same invariant.

Event_Ingest is the one exception in the other direction: it must accept the new vocabulary and the
Event_Id *before* the triggers are enabled, or the first row change produces an HTTP 422 and a
dead-letter row instead of an event. So the enable order is: Growth_OS ingest first, SaaS triggers
second, Readonly path third.

### Secrets

Credential installation is operator work done over SSH into `/srv/vq/app/.env`, or set by the agent
from a file. No secret value passes through conversation, a page, a log line or an error message.
This design therefore never has a step that reads a credential back; every component that needs one
names the variable and nothing else, which is the guarantee `safe.py` already provides and which
§"Non-disclosure" below extends to the new variables.

### Component boundaries and import direction

New modules, and the direction each may import. The existing graph has `actions` as a leaf,
`registry` above it, `auth` → `db`, and `ui` → `nav` → `registry`; `readiness` reaches
`integrations` which imports `ui`, which is why `nav` defers its `readiness` import. Nothing below
closes a cycle in that graph.

| New module | Purpose | May import | Must not import |
| --- | --- | --- | --- |
| `money.py` | Money_Amount: minor units, ISO 4217 exponents, canonical text, parse | standard library only | anything in the app |
| `mask.py` | Email_Mask | standard library only | anything in the app |
| `fx.py` | Fx_Rate_Record lookup and cache | `money`, `db`, `safe` | `affiliates`, `referrals` |
| `ingest.py` | Event_Ingest payload contract, validation, dead-letter writes | `money`, `db`, `safe` | `affiliates` (it is called *by* the route, which then dispatches) |
| `saaslink.py` | `Readonly_Role` connection, Backfill, Reconciler | `money`, `db`, `safe`, `ingest` | `affiliates`, `portal` |
| `linking.py` | Referrer_Classifier, Link_Registry, Unmatched_Queue | `db`, `auth`, `ui`, `money` | `portal` |
| `scope.py` | Scoped_Accessor: the only creator-scoped query path | `db`, `money`, `mask` | `portal`, `ui` |
| `portal.py` | Creator_Portal rendering and routes | `scope`, `money`, `mask`, product facts | **`db`** |
| `tokens.py` | Token_Manager | `db`, `auth`, `common` (for `save_draft`) | `portal`, `scope` |
| `crmsync.py` | CRM_Sync into Twenty | `integrations`, `db`, `safe` | `portal` |
| `errors.py` | Error_Bridge: Sentry issue list and resolve | `integrations`, `auth`, `safe`, `ui` | `registry` (it is reached *from* `products`) |

Two of those rows are load-bearing rather than tidy:

**`portal.py` must not import `db`.** That is the mechanism for R15.1 and R15.6. A module with no
database handle cannot issue an unscoped query by accident, by a later edit, or under a deadline.
The claim "Creator_Portal issues no database query outside Scoped_Accessor" then reduces to a
statement about the import graph, which a test can assert without parsing SQL or markup.
*Alternative considered:* leave the portal in `affiliates.py` and add a reviewer rule or a runtime
contextvar guard that rejects untagged queries. The reviewer rule is not checkable. The contextvar
guard puts a branch in `db.q`, which every page in the application uses, to protect one page — and
it still permits a scoped-looking query with the wrong predicate. The import boundary is cheaper
and stricter, and it leaves `db.q` untouched.

**`errors.py` is reached from `products.py`, not the reverse.** Sentry is a Tier_Native entry, so
validation rule 5 fixes its route at `/admin/products/sentry`; the Error_Bridge page has to *be*
that page. `products.py` gains a small dispatch table, `_PANEL_RENDERERS: dict[str, Callable]`,
consulted in place of the generic `_read_panels` when a product has a richer page. *Alternative
considered:* put the Error_Bridge on its own route, `/admin/errors`, and leave Sentry with the
generic product page. Rejected: it gives one product two admin pages, the richer one is the one the
registry does not record, and the generic page would render "Records returned: 37" where R20.4 asks
for titles, origins, counts and timestamps.

### The scheduler

Ten n8n workflows are active today. This feature adds two and amends none:

| File | Schedule | Calls |
| --- | --- | --- |
| `14_saas_reconcile.json` | daily, after the backup window | `POST /saas/reconcile`, then notify when the divergence count is above zero |
| `15_commission_retry.json` | hourly | `POST /commissions/retry-deferred` — applies deferred refunds (R3.4), creates commissions whose relationship arrived late (R3.5), and retries commissions deferred for a missing FX rate |

Both are generated by `scripts/build_workflows.py` and imported inactive by
`scripts/n8n-import.sh`, which is the existing contract. Both endpoints carry
`Depends(require_key)`, matching every other n8n-called endpoint; neither renders a page, so
Role_Rank does not apply to them and R18.5 is satisfied by the API-key dependency.

**Why not fold the retry into the reconcile workflow?** Different periods. Reconciliation compares
totals over a bounded range and is expensive enough to want once a day; a deferred commission is
money a creator is owed and should not wait up to 24 hours for a `referral_linked` event that
arrived five minutes late.

## Components and Interfaces

### 1. Webhook_Bridge (SaaS repository)

Supabase's built-in Database Webhook UI can add static headers but cannot compute a digest over the
request body, and R1.2 requires an HMAC-SHA256 over the raw body. So the bridge is a hand-written
plpgsql function plus per-table row triggers, which is still "SQL and Supabase configuration alone"
and still requires no SaaS_Platform application code (R1.5).

```sql
-- SaaS repository. Schema growth_os, so nothing collides with product objects.
CREATE OR REPLACE FUNCTION growth_os.emit_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE
  payload  jsonb;
  body     text;
  secret   text;
  sig      text;
BEGIN
  payload := growth_os.build_event(TG_TABLE_NAME, TG_OP, NEW, OLD);
  IF payload IS NULL THEN RETURN NEW; END IF;           -- change carries no event
  body   := payload::text;
  secret := growth_os.webhook_secret();                 -- reads vault.decrypted_secrets
  sig    := encode(extensions.hmac(body, secret, 'sha256'), 'hex');
  PERFORM net.http_post(
    url     := growth_os.growth_events_url(),
    body    := payload,
    headers := jsonb_build_object('Content-Type','application/json','X-Signature',sig)
  );
  RETURN NEW;
END $$;
```

Three points carry the design weight:

**The secret is read from Supabase Vault, never written into the function body.** `pg_net` calls are
visible in `net._http_response`, and a function body is readable by anyone who can read
`pg_proc`. `growth_os.webhook_secret()` selects from `vault.decrypted_secrets` by name, so rotating
the secret is a Vault update and not a migration.

**`build_event` is the translation layer.** Supabase's native webhook envelope is
`{"type","table","schema","record","old_record"}`, which is not the shape `/events` accepts and
carries no event name. `build_event` maps a table and operation to one of the names in R2.1-R2.2 and
projects only the columns that name needs, returning NULL for a change that carries no event (for
example an UPDATE that touched only an internal column). That keeps the 64-KiB bound of R1.4 easy
to honour and keeps SaaS columns Growth_OS has no business seeing out of the payload entirely.

**Event_Id is deterministic, not random.** It is a digest over the facts that identify the change:

```
event_id = encode(digest(
    concat_ws(':', TG_TABLE_SCHEMA, TG_TABLE_NAME, <primary key text>, TG_OP, <row change timestamp>),
    'sha256'), 'hex')
```

A deterministic id makes three separate requirements fall out of one mechanism. A replayed delivery
collides on the Event_Store unique constraint, so R3.2 holds. A Backfill row for a change the
webhook already delivered computes the same id from `Readonly_View`, so re-running Backfill over a
range leaves the row count unchanged and R5.2 holds without a separate dedupe rule. And a manual
re-trigger during an incident cannot double-pay, because the duplicate never reaches
Commission_Engine.

*Alternative considered: a random UUID per delivery.* Simpler in the trigger, and `pg_net` does not
auto-retry so same-id replays would be rare. It lost because Backfill then needs its own
deduplication rule against the same source rows, and two rules for one invariant is how the two
referral ledgers came to disagree in the first place.

The trigger set covers `profiles`, `referral_relationships`, `referral_codes`,
`referral_commissions` and the payment and subscription tables (R1.6).

### 2. Event_Ingest

`POST /events` keeps its route, its HMAC check and its 401-on-mismatch behaviour. What changes is
everything after the signature check, which moves out of `main.py` into `ingest.py` so it can be
tested without an HTTP client and so `main.py` stays a router.

```python
# ingest.py
EVENT_NAMES: frozenset[str] = frozenset({
    "signed_up", "backtest_run", "paper_deployed", "subscribed", "cancelled",   # R2.1
    "payment_succeeded", "refunded", "trial_started", "trial_ended",            # R2.2
    "referral_linked", "plan_changed", "last_active",
})

@dataclass(frozen=True, slots=True)
class Accepted:
    event_id: str
    event: str
    email: str
    props: dict
    duplicate: bool          # True when the Event_Id was already present

class Rejected(Exception):
    status: int              # 422 only; 401 never reaches here
    reason: str              # closed vocabulary, written to the dead-letter store

def ingest(raw: bytes, parsed: dict) -> Accepted      # raises Rejected
def dead_letter(raw: bytes, reason: str) -> None       # R3.6
```

Validation order matters and is fixed:

1. Size. A body over 65536 bytes is rejected before parsing (R1.4 bounds the accepted size, so
   anything larger is not a 2000 ms promise this design is willing to make).
2. Shape: `event` and `email` present, `event_id` present (R3.1).
3. Currency: where the payload carries a currency, it must be three uppercase letters present in
   the ISO 4217 table in `money.py`; absent or malformed is 422 (R2.8).
4. Per-event required fields. `payment_succeeded` needs a payment identifier, a Money_Amount, a plan
   identifier and a payment timestamp, and 422s when any of the four is missing (R2.3). `refunded`
   needs the refunded payment's identifier and a refund timestamp (R2.4).
5. Unknown event name: recorded, HTTP 202, no commission logic (R2.7). Note the deliberate
   asymmetry with step 2 — an *unknown* name is accepted and parked, a *malformed payload* is
   rejected, because an unknown name is how SaaS_Platform will add an event before Growth_OS knows
   about it, and dropping those loses history for no safety gain.

The commit happens before the response returns (R1.4): a single `INSERT ... ON CONFLICT (event_id) WHERE event_id IS NOT NULL
DO NOTHING RETURNING id` tells the caller in one round trip both that the row is durable and
whether it was new. When it was not new the handler returns 200 and dispatches nothing — this is the
duplicate branch of R3.2, and it is what makes a retrying bridge safe at the top of the stack
rather than only at the commission index.

Dispatch after acceptance, and only for a new row:

| Event | Dispatch |
| --- | --- |
| `signed_up` | consent, then `attribute_signup` for analytics labelling only (R13.5, R13.7) |
| `payment_succeeded` | `Commission_Engine.on_payment` |
| `refunded` | `Commission_Engine.on_refund` |
| `referral_linked` | `linking.record_relationship`, then the late-relationship sweep (R3.5) |
| `plan_changed`, `subscribed`, `cancelled` | `crmsync.enqueue` (R19.2) |
| profile change | `crmsync.enqueue` (R19.1) |
| everything else | recorded only |

**Signature verification is unchanged and stays in `main.py`.** It reads the raw body before JSON
parsing, which is the only correct order, and `ingest.py` never sees the signature. Moving it would
risk re-serialising the body and comparing a digest over different bytes.

### 3. Readonly_Role and Readonly_View (SaaS repository)

A numbered, idempotent SaaS migration following `047_tenant01_restricted_payment_methods_role.sql`
(R4.6). The role is created `NOSUPERUSER NOBYPASSRLS` (R4.1), granted `USAGE` on the view schema and
`SELECT` on the views only, and granted nothing on any table (R4.2). `REVOKE ALL ON SCHEMA public
FROM growth_readonly` is explicit rather than assumed, because the default `PUBLIC` grant on
`public` is exactly the hole this role exists to avoid.

The views expose only the columns Requirements 5, 8 and 19 need (R4.3):

| View | Columns | Serves |
| --- | --- | --- |
| `growth_ro.accounts` | account id, lower-cased email, created_at, current plan, subscription state, last_active_at | R5.3, R19.1, R19.2, R21.6 |
| `growth_ro.payments` | payment id, account id, amount minor units, currency, paid_at, refunded_at, plan | R5.3, R21.1, R21.3 |
| `growth_ro.referral_relationships` | referrer account id, referred account id, code, created_at, status | R5.3, R8.1, R13.1 |
| `growth_ro.referral_codes` | code, owner account id, created_at | R8.1 |

No view exposes a PAN, a payment instrument, a telephone number or a credential, which is how R17.5
is enforced at the boundary rather than at the renderer. `growth_ro.accounts` exposes the email
because CRM_Sync and the admin area need it (R19.1, R17.6); masking happens in Growth_OS at the
portal, not here, because the admin area legitimately needs the unmasked value.

Growth_OS connects as this role using `SAAS_READONLY_DSN` (R4.4) through a dedicated connection
helper in `saaslink.py` that is separate from `db.conn()`. Separate on purpose: `db.DSN` is the
Growth_OS database and a helper that could return either would eventually return the wrong one.

```python
# saaslink.py
@contextmanager
def readonly() -> Iterator[psycopg.Connection]:
    """SaaS_Platform as Readonly_Role. Opens read-only, so a write is refused twice."""
    dsn = os.getenv("SAAS_READONLY_DSN", "")
    if not dsn:
        raise Unavailable(Reason.NOT_CONFIGURED, check_vars=["SAAS_READONLY_DSN"])
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        c.read_only = True
        yield c
```

Setting `read_only` on the session is belt-and-braces: PostgreSQL rejects the write because the role
holds no privilege (R4.5), and the session setting rejects it before it leaves the client. When a
query is refused, `saaslink` records the refusal with `safe_detail(Reason.CONFIGURATION_ERROR,
check_vars=["SAAS_READONLY_DSN"])` and the caller continues with its remaining measures, which is
the "record and continue" half of R4.5.

### 4. Backfill and Reconciler

```python
# saaslink.py
@dataclass(frozen=True, slots=True)
class Range:
    start: date
    end: date            # exclusive

def backfill(window: Range, *, limit: int = 5000) -> BackfillReport
def reconcile(window: Range) -> ReconcileReport
```

Backfill reads through `Readonly_View`, derives the same Event_Id the trigger would have produced,
and inserts with `ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING` (R5.1, R5.2). It is admin-started over a
bounded range (`POST /saas/backfill`, `require_admin`, a form on the admin page) rather than
scheduled, because an unbounded historical load is not something a cron expression should be able
to start.

Reconciler compares six measures over a bounded range (R5.3) and writes one row per differing
measure (R5.4):

| Measure | SaaS side | Growth_OS side |
| --- | --- | --- |
| `account_count` | `growth_ro.accounts` | distinct `product_events.user_email` with `signed_up` |
| `payment_count` | `growth_ro.payments` | `payments` |
| `payment_total_{CCY}` (one per currency) | `sum(amount_minor)` grouped by currency | `sum(amount_minor)` grouped by currency |
| `refund_count` | `refunded_at IS NOT NULL` | `payments.refunded_at IS NOT NULL` |
| `relationship_count` | `growth_ro.referral_relationships` | `attributions` sourced from a relationship |
| `delivery_lag_seconds` | source row timestamp | `product_events.occurred_at` (R5.6) |

Totals are grouped by currency, never summed across currencies — the same reason Settlement_Currency
exists. `delivery_lag_seconds` is recorded as an observation (p50 and max over the examined rows)
rather than compared, since it has no SaaS-side counterpart to differ from.

Reconciler issues `SELECT` only against SaaS_Platform and `INSERT` only into
`reconciliation_divergences` on the Growth_OS side. It never touches `payments`, `commissions` or
`payouts` (R5.7). That is worth stating as a prohibition rather than an omission: the tempting next
feature is "and then fix the divergence automatically", and an auto-fixer that mis-reads a currency
would rewrite money with no human in the loop.

The unresolved divergence count appears on the admin dashboard as a KPI card alongside
"Commissions owed" (R5.5), linking to `/admin/reconciliation`.

### 5. `money.py` — the Money_Amount representation

```python
@dataclass(frozen=True, slots=True)
class Money:
    minor: int        # signed; negative for a clawback adjustment
    currency: str     # three uppercase letters, present in EXPONENTS

EXPONENTS: dict[str, int]          # ISO 4217 decimal exponents: INR 2, USD 2, JPY 0, BHD 3
SYMBOLS: dict[str, str]            # display only; never parsed

def parse_currency(raw: str) -> str                  # raises BadCurrency
def from_major(value: Decimal, currency: str) -> Money
def to_major(amount: Money) -> Decimal
def format_money(amount: Money) -> str               # canonical, round-trippable
def parse_money(text: str) -> Money                  # inverse of format_money
def display(amount: Money) -> str                    # symbol + grouping, for pages
def percent_of(amount: Money, rate: Decimal) -> Money
def convert(amount: Money, rate: Decimal, to_currency: str) -> Money
```

`Money` is minor units and a code, because that is what R6.1 says and because it removes the
category of defect where a rupee value and a paise value meet in the same expression. Integers also
make the commission arithmetic exact up to one documented rounding step.

**The round-trip pair is the point of `format_money`/`parse_money` (R6.5).** `format_money` emits
`"1,234.56 INR"`: the amount rendered at the recorded currency's exponent, with thousands grouping,
and the code as a suffix. `parse_money` strips grouping separators, reads the trailing code, and
recovers `minor` using that code's exponent. Round-trip therefore holds for a zero-exponent currency
(`"1234 JPY"`), a three-exponent currency (`"1.234 BHD"`) and a negative amount
(`"-1,234.56 INR"`) without a special case, because the exponent is recovered from the code rather
than guessed from the text. `display` prefixes the symbol for pages (R6.8) and is explicitly *not*
required to round-trip; `parse_money` ignores a leading symbol so it tolerates `display` output, but
only `format_money` output is guaranteed.

*Alternative considered: store `NUMERIC(12,2)` plus a currency column.* It is a smaller migration
and keeps existing `sum()` queries working untouched. It lost on JPY and BHD: a fixed scale of 2 is
wrong for both, and silently wrong — a BHD amount would lose its third decimal on insert with no
error. Since this feature exists partly to let "USD-denominated SaaS revenue and INR payouts coexist
without a silent unit error", a representation that can produce one is not acceptable.

**Rounding.** `percent_of` rounds half-up away from zero, matching the existing `money()` helper in
`affiliates.py` (`ROUND_HALF_UP`) and matching PostgreSQL's `round(numeric)` so the Python and SQL
sides of the migration agree on ties, including negative ties. One rounding step per commission, at
the point the rate is applied; `convert` rounds once too, and the order is fixed as
*convert-then-rate* or *rate-then-convert* — this design uses **rate-then-convert**: apply the rate
to the source Money_Amount, then convert the result. That keeps `rate_pct × base` in the currency the
creator's contract is written against and means the stored source and settlement amounts are
consistent with the one stored rate.

### 6. `fx.py` — the Fx_Rate_Record and its named source

R6.6 needs a rate, a source identifier and an observation timestamp. This was the open dependency;
it is resolved as follows.

**Source: Frankfurter, at `https://api.frankfurter.dev`, which republishes the European Central
Bank's daily reference rates and needs no API key** ([frankfurter.dev](https://frankfurter.dev/),
[v1 API](https://frankfurter.dev/v1/)). Configured by `FX_RATE_BASE_URL` with that default, and
`FX_RATE_API_KEY` empty by default and sent as a bearer token when set, so moving to a keyed
provider is configuration rather than code. ECB rates cover INR and roughly thirty currencies and
publish around 16:00 CET on TARGET working days. *Content paraphrased from the cited pages.*

Chosen over the alternatives for a specific reason in each case:

- **A keyed commercial provider** (openexchangerates, exchangerate.host) would be more complete, but
  it adds a credential that must be installed over SSH before any USD commission can be computed,
  and the free tiers pin the base currency to USD. Keyless means the FX path works the moment the
  code deploys.
- **The RBI reference rate** is the most defensible source for an INR obligation, but it publishes
  no stable JSON API; scraping a PDF into a money calculation is worse than using ECB.
- **The gateway's own settlement figure** is arguably the most honest number — it is the rate at
  which the business actually received the money — but Growth_OS cannot assume the SaaS payment
  tables carry one, and R1.5 forbids SaaS application changes to add it. Recorded as the preferred
  future source: if a settlement amount appears in `growth_ro.payments`, `fx_source` becomes
  `razorpay_settlement` and the HTTP lookup is skipped.

```python
@dataclass(frozen=True, slots=True)
class FxRate:
    base: str
    quote: str
    rate: Decimal          # 1 base = rate quote
    source: str            # e.g. "frankfurter.dev/ecb"
    observed_at: datetime  # the publication date the source returned, not the date requested
    rate_date: date

class RateUnavailable(Exception): ...

def rate_for(base: str, quote: str, on: date) -> FxRate    # raises RateUnavailable
```

**Failure modes, and what each one does.**

| Failure | Behaviour |
| --- | --- |
| The requested date is a weekend or an ECB holiday | Not a failure. The source answers with the rates published on or before that date; `fx.py` records the **returned** date as `rate_date` and `observed_at`, never the requested date. Recording what was returned rather than what was asked for is what makes the stored record true regardless of the provider's gap-filling rule. |
| The source is unreachable, times out, or returns a non-2xx | `RateUnavailable`. |
| The currency pair is absent from the response | `RateUnavailable`. |
| The response parses but the rate is zero, negative or non-numeric | `RateUnavailable`. A zero rate would silently produce a zero commission. |

**What Commission_Engine does when no rate is available at commission time: it defers.** It records
the payment, writes a row in `deferred_commissions` carrying the payment id, the reason
`fx_unavailable` and an attempt count, and creates **no** commission row. The hourly
`15_commission_retry.json` workflow retries it. A deferral older than `FX_DEFER_ALERT_HOURS`
(default 24) is surfaced on the admin dashboard beside the divergence count.

This is the one place in the design where doing nothing is clearly better than doing something.
A stale or guessed rate written into a commission is a number a creator will be paid on and that
nobody will ever re-examine; a deferred commission is visible, retryable and cannot be wrong.

Rates are cached in `fx_rates` keyed on `(base, quote, rate_date)`, so one lookup serves every
commission for that pair and day, the commission computation is deterministic, and the multi-currency
tests of R22.4 run with no network by seeding the cache.

### 7. Commission_Engine

`affiliates.py` keeps `on_payment` and `on_refund` as the entry points; both gain currency handling
and both lose their reliance on the `UNIQUE (payment_id, status)` constraint.

```python
def on_payment(email, payment_id, amount: Money, plan, paid_at) -> dict | None
def on_refund(payment_id, refunded_at) -> dict | None
def retry_deferred(limit: int = 500) -> dict      # driven by workflow 15
```

Changed behaviour, requirement by requirement:

- **Currency (R6.6, R10.7).** A commission row stores the source Money_Amount, the Settlement_Currency
  Money_Amount, the rate applied and — when the currencies differ — the Fx_Rate_Record. When they
  match, the FX columns stay NULL and `src_*` mirrors the settlement amount, so a reader never has
  to branch on "is this a converted row" to total a column.
- **Eligibility comes from the relationship, not the click (R13.1, R13.2).** `attribute_signup`
  keeps writing `attributions` rows for analytics, and `on_payment` stops consulting the click
  window. `AFF_COOKIE_DAYS` survives only as the window within which a `clicks` row may be
  *labelled* against a signup (R13.5), and the `no matching click within window` flag reason is
  retired (R13.6). Self-referral and disposable-domain checks stay.
- **Late relationship (R3.5).** A payment with no recorded relationship is recorded and a
  `deferred_commissions` row written with reason `no_relationship`. When a later `referral_linked`
  event supplies a relationship whose `created_at` precedes the payment timestamp, the retry sweep
  creates the commission. When it does not precede the payment, R10.4 applies instead and the
  commission is created with status `flagged` for admin review.
- **Deferred refund (R3.4).** A `refunded` event for an unknown payment writes a
  `deferred_refunds` row rather than being dropped, and the retry sweep applies it when the
  matching `payment_succeeded` arrives.
- **Recurring window (R10.5).** Unchanged in substance: a payment more than `AFF_RECURRING_MONTHS`
  months after the account's first non-refunded payment is recorded with no commission row. The
  existing `days > RECURRING_MONTHS * 30.5` approximation is replaced by a calendar-month interval
  so "twelve months" means twelve months.
- **Clawback (R11.1, R11.2).** A refund on a `pending` or `payable` commission with no payout sets
  status `clawed_back`. A refund on a `paid` commission inserts one adjustment row carrying the
  negated settlement Money_Amount and `adjustment_reason = 'refund_clawback'`.

### 8. Payout_Engine

`run_payouts` keeps its shape and gains four things.

- **Settlement_Currency only (R6.7).** Commissions are aggregated by their settlement minor-unit
  column, so a creator with USD and INR referrals receives one INR payout.
- **Both populations (R12.1).** The aggregation runs over Creator_Referrer commissions and
  User_Referrer commissions alike. A User_Referrer has no `affiliates` row today, so this feature
  creates a lightweight one with `kind = 'user_referrer'` at first commission, which is what lets a
  single `payouts` table, a single TDS calculation and a single `/admin/payouts` page serve both.
- **Held payouts (R12.5, R12.6).** A missing PAN or a missing payout method produces a payout row
  with status `held` and a recorded reason, instead of today's silent skip. A held payout still
  carries its gross, TDS and net, so the creator's statement is correct the moment the gap is filled.
- **A statement per payout (R12.9).** Gross, TDS and net for the period, queued through
  `save_draft` so it passes the compliance gate like every other outbound message.

**The `_INR`-suffixed settings keep their names.** `AFF_MIN_PAYOUT_INR` and `TDS_THRESHOLD_INR` are
read as Settlement_Currency amounts (R6.7) even though the suffix says INR. *Alternative considered:
rename them to `AFF_MIN_PAYOUT` and `TDS_THRESHOLD`.* Rejected, and not on taste: a rename means
every existing deployment's `.env` silently falls back to the code default, which would move a live
payout threshold and a live tax threshold without anyone editing a number. The contract template
also interpolates `{{min_payout}}` from the same setting into a document creators have already
signed. The suffix is documented as misleading in `.env.example` and in the code comment, and the
default stays INR, which is the only currency Section 194H is defined in.

TDS is unchanged in formula (R12.2, R12.3): financial-year gross from `_fy_start`, plus the current
gross, compared against the threshold; `TDS_RATE` applied to the current gross when it crosses,
zero when it does not.

### 9. Referrer_Classifier, Link_Registry and Unmatched_Queue

```python
# linking.py
Classification = Literal["creator_referrer", "user_referrer"]

def classify(referrer_account_id: str) -> Classification          # R8.2, R8.3
def rate_for(referrer_account_id: str) -> tuple[Decimal, Classification]
def record_relationship(payload: dict) -> None                    # R8.1, R9.3
def propose_link(affiliate_id: int, account_id: str) -> None      # R9.2, email match only
def confirm_link(affiliate_id, account_id, *, actor, token=None, ip_hash=None) -> int
def unmatched() -> list[dict]                                     # R9.7
```

Classification is a lookup, not a heuristic: a confirmed `link_registry` row means Creator_Referrer,
its absence means User_Referrer (R8.2, R8.3). An email match between `affiliates.email` and a SaaS
account is recorded as a *proposed* link and never classifies anyone (R9.2) — the whole reason this
component exists is that a creator may hold a product account under a different address, and
trusting an address match would let anyone who signs up with a creator's email collect that
creator's rate.

Rate selection (R8.4-R8.6): `rate_override` when present, otherwise the `AFF_TIERS` rate for the
affiliate's active paid user count, otherwise — for a User_Referrer — the flat `REF_USER_RATE_PCT`,
default 20.

**R8.7 is a consequence, not a separate branch.** A person holding both an `affiliates` row and an
ordinary SaaS account is a Creator_Referrer for every referral attributed to that person, because
classification keys on the referrer account id through `link_registry` and `link_registry` holds at
most one confirmed account per affiliate and at most one affiliate per confirmed account (R9.6,
enforced by two unique constraints rather than by code).

**Provisional commissions and recomputation (R9.4, R9.5).** While a referrer sits in
Unmatched_Queue, commissions are created at the User_Referrer rate and marked `provisional = true`.
When a link is confirmed, each provisional commission is recomputed at the Creator_Referrer rate and
**one adjustment row per recomputed commission** is written, with `adjustment_reason =
'rate_correction'` and the amount equal to the difference. Recomputing in place would be simpler and
is wrong: a commission that has already been paid out cannot change its historical amount without
making a settled payout statement false.

This is the reason `adjustment_reason` exists as a column rather than `status = 'adjustment'` alone,
and it is the reason the `UNIQUE (payment_id, status)` constraint has to go — see Data Models.

Classification changes are recorded with the previous classification, the new one, the actor and the
timestamp (R8.8) in `classification_history`.

Confirmation requires Role_Rank `admin` or above for the admin path (R9.9), and the creator path
records the Creator_Token used, the confirmation timestamp and a hash of the request source address
(R9.8) using the existing `_h()` helper.

### 10. Scoped_Accessor and Creator_Portal

```python
# scope.py — the only creator-scoped query path (R15.6)
@dataclass(frozen=True, slots=True)
class Scope:
    affiliate_id: int
    code: str
    name: str
    status: str

class ScopedAccessor:
    @classmethod
    def for_token(cls, token: str) -> "ScopedAccessor | None":
        """Resolve a Creator_Token to exactly one affiliate, or None (R15.2, R15.5, R16.2)."""

    # Each method issues exactly one query, and every query is predicated on self._scope.affiliate_id
    def summary(self) -> dict                      # R14.1
    def referred_accounts(self) -> list[dict]      # R14.2, masked email
    def commissions(self) -> list[dict]            # R14.3, R14.4
    def payouts(self) -> list[dict]                # R14.1
    def payout_commissions(self, payout_id: int) -> list[dict]   # R14.5
    def clicks_by_content(self) -> list[dict]      # R14.1
```

Three mechanisms together, because no one of them is sufficient:

1. **Resolution before any query (R15.2).** `for_token` is the only constructor. It resolves the
   token to one affiliate id and returns `None` on failure, so no instance exists without a bound
   id. There is no setter and `Scope` is frozen.
2. **Predicate on every query (R15.3).** Every method routes through a private
   `_q(sql, params)` that asserts the bound affiliate id is among the parameters it is about to
   send, and raises otherwise. `payout_commissions(payout_id)` is the one method taking a
   caller-supplied identifier, and its `WHERE` clause carries both `payout_id = %s` **and**
   `affiliate_id = %s`, so a guessed payout id from another creator returns zero rows rather than
   someone else's commissions.
3. **No query path at all in the renderer (R15.1, R15.6).** `portal.py` does not import `db`. The
   claim that the portal issues no query outside the accessor is then a property of the import
   graph.

`portal.py` owns `GET /p/{token}` (moved out of `affiliates.py`, same path) and renders: the
existing link, click, signup, paid-user, rate, pending, payable, paid-out, clicks-by-content and
payout displays (R14.1); one row per referred account with masked email, signup date, current plan
and commission total (R14.2, R17.4); one row per commission with date, base Money_Amount, rate,
resulting Money_Amount and status (R14.3); the source amount, settlement amount and rate wherever an
Fx_Rate_Record is present (R14.4); and the commissions each payout settled (R14.5). Every claim about
VyomQuant comes from `product_facts.json` (R14.6) and no profit, return or win-rate figure appears
anywhere (R14.7) — the compliance rule the steering document makes non-negotiable.

A token that does not resolve, or resolves to a revoked token, yields HTTP 404 with no rendered data
(R15.5, R16.2). 404 rather than 403, so a probe cannot distinguish a wrong token from a revoked one.

R15.7 is satisfied by documentation rather than code: PostgreSQL row-level security on the
creator-readable tables is recorded in the module docstring and the README as the upgrade path, with
Scoped_Accessor named as this feature's enforcement mechanism.

### 11. Token_Manager

```python
# tokens.py
def issue(affiliate_id: int, *, actor_id: int | None) -> str
def rotate(affiliate_id: int, *, actor_id: int, reason: str) -> str   # R16.1
def revoke_all(affiliate_id: int, *, actor_id: int | None, reason: str) -> int  # R16.3, R16.6
def resolve(token: str) -> int | None        # active tokens only; used by ScopedAccessor
```

`affiliates.token` is a single column with a UNIQUE constraint, which cannot express "this token was
revoked on this date by this person for this reason". So `creator_tokens` becomes the authority and
`affiliates.token` is maintained as a mirror of the current active token, because `invite_affiliate`,
`/contract/{token}` and the payout statement email all build links from it and breaking those is not
worth the tidiness.

Rotation issues `secrets.token_urlsafe(24)` — 24 random bytes, 192 bits, meeting R16.1's floor — and
revokes the previous token **in the same transaction** as the new issue, so there is no window in
which both work or neither does. That requires a single `db.conn()` block rather than two `q()`
calls, which is the one place in this feature where the existing one-statement-per-connection helper
is not enough.

Rotation queues a message to the creator carrying the new portal link through the existing draft and
approval path (R16.4). No fixed-calendar expiry (R16.5): a creator keeps access to earnings
statements for as long as the programme relationship lasts. An affiliate moving to `terminated` or
`declined` revokes every token and NULLs the mirror (R16.6), which makes `/contract/{token}` 404 as
well. Statuses `invited`, `active` and `paused` accept the current token (R16.7). Rotation and
revocation require Role_Rank `admin` or above (R16.8).

### 12. Email_Mask

```python
# mask.py
REPLACEMENT = "*****"        # fixed run; length carries no information about the input

def mask_email(address: str | None) -> str
```

`mask_email` returns the first character of the local part, then `REPLACEMENT`, then `"@"` and the
domain unchanged (R17.1). `"alice@vyomquant.in"` and `"a@vyomquant.in"` both produce
`"a*****@vyomquant.in"`, which is R17.3: a one-character local part is not a special case and does
not advertise itself as one.

The fixed run is the design decision. Masking with a run proportional to the local part's length
would leak the length, and for a short local part that materially narrows a guess.

Degenerate inputs return the constant `REPLACEMENT` with no domain: `None`, the empty string, a
value with no `"@"`, a value whose local part is empty. Returning the input unchanged for a
malformed address is the obvious shortcut and is exactly how a full address reaches a page.

### 13. CRM_Sync into Twenty CRM

Twenty is already a live, verified Tier_Native entry: the registry declares `list_people`,
`create_person` and `list_companies`, and the connector is verified against
`https://vyomquant.twenty.com` with `TWENTY_PROBE_PATH=/rest/people?limit=1`. CRM_Sync uses that
connector path rather than a new HTTP client.

**Resolving the upsert question (R19.3, R19.4).** An upsert keyed on a lower-cased email needs either
a Twenty-side unique constraint or a lookup-then-create. Both were examined:

- *A Twenty-side unique constraint on `emails.primaryEmail`.* `emails` is a composite standard field;
  uniqueness on it is not dependably available across Twenty versions, and it would put the guarantee
  R19.4 states in a remote system's configuration that this repository cannot test or assert.
- *A bare remote lookup-then-create.* It is a race. Two deliveries of one profile change can both
  observe "absent" and both create, which is precisely the duplicate R19.4 forbids.

**Chosen: a Growth_OS primary key is the uniqueness authority, and the remote lookup is a one-time
reconciliation for records that predate this feature.**

```sql
CREATE TABLE IF NOT EXISTS crm_links (
  email_lower      TEXT PRIMARY KEY,
  twenty_person_id TEXT,
  state            TEXT NOT NULL DEFAULT 'claimed'
                   CHECK (state IN ('claimed','linked','failed')),
  attempts         INTEGER NOT NULL DEFAULT 0,
  last_error       TEXT,
  created_at       TIMESTAMPTZ DEFAULT now(),
  synced_at        TIMESTAMPTZ
);
```

```python
# crmsync.py
def sync_person(email: str, *, name: str | None, subscription_state: str | None) -> str
```

1. `INSERT INTO crm_links (email_lower) VALUES (lower(email)) ON CONFLICT DO NOTHING RETURNING
   email_lower`. The row either exists or this call created it; the primary key decides, once, under
   PostgreSQL's serialisation rather than the network's.
2. This call created it, or the row is `claimed` with a NULL person id: look the person up remotely
   by filtered email, create only when absent, store `twenty_person_id` and set `state = 'linked'`.
3. The row is `linked`: PATCH the known person id with name and subscription state (R19.1, R19.2).

Three catalog additions are needed in `actions.py`, and they interact with the existing catalog
rules:

| Pair | Method, path | Note |
| --- | --- | --- |
| `("twenty", "find_person")` | GET `/rest/people?filter=emails.primaryEmail[eq]:{email}&limit=1` | read action; no catalog-rule interaction |
| `("twenty", "update_person")` | PATCH `/rest/people/{person_id}` | a write action whose name matches neither `create_*` nor `*_draft`, so it needs a `CATALOG_EXEMPTIONS` entry (see below) |
| `("sentry", "resolve_issue")` | PUT `/api/0/issues/{issue_id}/` | same, and covered in §14 |

Both new write actions take a `CATALOG_EXEMPTIONS` entry with a written reason, which is what that
closed, enumerated list exists for. `update_person` mutates a CRM record field and sends nothing to
anybody — and `catalog_violations` rule 2 still applies unexempted, confirming neither path contains
a transmit segment. R19.7 ("send no message to any person, write only record fields") is therefore
checkable by the existing `catalog_violations()` test rather than by inspection.

**The outbound call path.** `run_integration_action` formats `{account_id}` into Chatwoot's path from
the environment, which is the right shape for configuration but the wrong one for per-call data like
an email or a person id. Rather than duplicate the request-and-response handling, `integrations.py`
grows one internal entry point and `run_integration_action` delegates to it:

```python
def call_action(provider: str, action: str, *,
                path_params: dict[str, str] | None = None,
                payload: dict | None = None,
                timeout: int = 10) -> tuple[int, dict]:
    """The single place a credential meets a socket. Refuses any pair absent from ACTIONS,
    percent-encodes every path parameter, and accepts no caller-supplied origin."""
```

Keeping one outbound code path matters more than avoiding a refactor of a tested module: two paths
means two places where a credential could be logged, a redirect followed cross-host, or a response
body leaked into an error message. `run_integration_action` keeps its HTTP-specific concerns — the
payload allow-list, the 422s, the method guards — and the existing tests for those are the check
that the refactor preserved behaviour.

**Retries (R19.5, R19.6).** Bounded exponential backoff up to `CRM_SYNC_MAX_ATTEMPTS` (default 5),
delays of 1, 2, 4, 8, 16 seconds with jitter, `attempts` and `last_error` recorded on the
`crm_links` row. On exhaustion the row moves to `state = 'failed'`, a dead-letter row is written to
the same store as R3.6, and processing continues with the remaining records.

### 14. Error_Bridge, and the registry change

#### The registry edit

| Change | Before | After |
| --- | --- | --- |
| `sentry` tier | `declared` | `native` |
| `FIRST_BATCH` | seven keys | eight keys, `sentry` added |
| `BACKLOG_TWELVE` | twelve keys | eleven keys, `sentry` removed |
| `OVERLAP_MEMBERSHIPS["error_tracking"]` | `{sentry, glitchtip}` | unchanged |
| `_CENSUS_SIZE` | 19 | unchanged |
| `glitchtip.backlog_reason` | "Overlaps Sentry for error tracking; the vendored tree is a deploy descriptor only." | records the withdrawal in favour of Sentry (R20.8) |
| `sentry.backlog_reason` | "Overlaps GlitchTip for error tracking; no winner chosen in this feature." | records the host-capacity rationale: 2 cores and 1.9 GiB available against Sentry's 4-core, 16-GiB requirement (R20.3) |
| Prose comments | "#: The seven First_Batch products", "#: The twelve Backlog_Twelve products" | eight and eleven |

The Sentry entry in full:

```python
RegistryEntry(
    key="sentry", label="Sentry", group="Operations", tier="native",
    overlap_group="error_tracking", version="26.10.0", vendored_dir="sentry-master",
    purpose="Application error and performance monitoring for both systems.",
    base_env="SENTRY_BASE_URL", probe_path_env="SENTRY_PROBE_PATH",
    default_probe_path="/api/0/projects/", probe_auth="bearer",
    probe_secret_envs=("SENTRY_AUTH_TOKEN",), action_secret_envs=("SENTRY_AUTH_TOKEN",),
    route="/admin/products/sentry", route_min_role="admin",
    read_actions=("list_issues",), write_actions=("resolve_issue",),
    backlog_reason=(
        "Origin is external: self-hosting needs 4 cores and 16 GiB against this host's "
        "2 cores and 1.9 GiB, so Sentry runs elsewhere and adds no container here."
    ),
    memory_note="Heavy: never co-locate on the Growth OS host. See README.",
    upstream="https://github.com/getsentry/sentry",
)
```

Four details in that entry are decisions, not transcription:

- **`backlog_reason` is retained on a native entry.** Validation rule 8 applies only to
  Tier_Declared, so a native entry may carry it, and R20.3 requires the rationale to be *recorded in
  the Product_Registry*. *Alternative considered: rename the field to `deployment_rationale`.* It
  reads better and it lost on churn — the rename touches eleven declared entries, validation rule 8,
  `_MIN_BACKLOG_REASON`, `nav.sidebar_marker`, `tests/nav_strategies.py`,
  `test_prop_label_escaping.py`, `test_prop_registry_validation.py` and `test_prop_secret_leakage.py`,
  for a naming improvement and no behaviour change. The field's meaning is widened in its comment
  instead: the recorded rationale for the deployment decision, which for a backlog product is why it
  is not deployed and for Sentry is why its origin is external.
- **`vendored_dir` stays `sentry-master`.** It names the tree the pinned version was read from, which
  `scripts/capture_pinned_versions.py` and `docs/pinned-versions.md` both still do, not the place the
  product runs. Changing it to `external` would make the README's "re-obtaining a vendored tree"
  section lie about a tree that is present on disk.
- **`SENTRY_ORG_SLUG` is deliberately *not* in `action_secret_envs`.** It is read by the action path,
  so the obvious move is to declare it beside the token the way Chatwoot declares
  `CHATWOOT_ACCOUNT_ID`. But `safe._secret_values()` redacts every declared credential value of six
  characters or more from every log record, and an org slug is a readable word — declaring it would
  redact the company name from log lines across the whole application. It goes in
  `sync_env_example.py`'s `EXTRAS` instead, which exists for exactly this: variables
  `integrations.py` reads that the registry does not model as credentials.
- **`default_probe_path` is `/api/0/projects/`**, which lists the projects the token can see and
  needs no org slug, so the probe works before the org is configured and reports `auth_error`
  distinctly from `endpoint_mismatch`.

GlitchTip stays in the registry as a Tier_Declared entry and stays in the `error_tracking` overlap
group. *Alternative considered: resolve the overlap by moving both entries to `overlap_group="none"`
and dropping `error_tracking` from `OVERLAP_MEMBERSHIPS`.* Rejected: the overlap census records
capability duplication that exists in the roster, not which product won. Both trees are still
vendored, GlitchTip is still a Sentry-compatible error tracker, and erasing the group would delete
the record that a choice was made. The choice is recorded where a choice belongs — in GlitchTip's
`backlog_reason`.

#### Every test and generated file that asserts a roster count

Called out here so the task phase updates each one deliberately rather than discovering it.

| Location | Assertion | Effect of this change |
| --- | --- | --- |
| `tests/test_registry_import.py`, `PURITY_GUARD` | `len(reg.REGISTRY) == 19` | **Still passes.** The census stays 19 because GlitchTip is retained. Must be re-run and confirmed, not assumed. |
| `tests/test_registry_import.py::test_importing_the_registry_opens_no_socket_and_needs_no_database` | `"entries 19" in stdout` | Still passes, same reason. |
| `tests/test_registry_import.py::test_the_shipped_registry_is_the_validated_output_not_the_raw_list` | `len(registry.REGISTRY) == 19` | Still passes. |
| `tests/test_integration_actions.py::test_all_seven_connectors_are_registered` | exact seven-key connector set | **Fails.** Must become the eight-key set with `sentry`, and the test name must change with it. |
| `tests/test_integration_connectors.py::test_all_seven_connectors_are_registered` | the same assertion in a second file | **Fails.** Both files hold the same class; update both or consolidate them. |
| `growth_api/app/integrations.py::integrations_page` | the literals `"Seven connector slots"`, `{configured}/7`, `{connected}/7` | **Wrong, silently.** Not a test, and it will read `8/7`. Replace all three with `len(CONNECTORS)`. |
| `tests/test_prop_action_payloads.py::test_the_mirrored_allow_list_covers_every_write_action` | `set(ALLOWED) == set(WRITE_KEYS)` | **Fails** once `resolve_issue` and `update_person` join the catalog. `ALLOWED` and `MINIMAL` both need entries. |
| `tests/test_repo_state.py::TestDeploymentBoundary::test_no_migration_numbered_005_or_higher` | files are exactly 001-004 | **Fails.** This feature adds 005-010. The assertion must become "every file is numbered, idempotent and 001-004 are unedited". |
| `tests/test_prop_migrations_idempotent.py::test_the_baseline_set_is_unchanged` | `applied_files() == BASELINE` | **Fails.** Must become a subset check on the 001-004 prefix. |
| `tests/test_prop_migrations_idempotent.py::test_this_feature_adds_no_migration` | `new_migrations() == []` | **Fails, and should.** The file's own docstring says the generator "becomes real the moment a 005 file appears"; this is that moment. Delete the test and let `test_any_new_migration_declares_itself_idempotent` do real work. |
| `tests/test_repo_state.py::TestGeneratedDocsAreInSync` | both `--check` generators report in sync | **Fails** until `python scripts/sync_env_example.py` and `python scripts/sync_readme_products.py` are re-run. Sentry joins `PROBEABLE`, so `.env.example` gains its block, and its `tier_text` changes from "Planned" to "Built in" in the README table. |
| `tests/test_repo_state.py::TestEnvExample::test_every_declared_variable_has_a_placeholder` | every `declared_env_names()` has a placeholder | **Fails** until `.env.example` is regenerated with `SENTRY_BASE_URL`, `SENTRY_PROBE_PATH`, `SENTRY_AUTH_TOKEN`. |
| `tests/test_repo_state.py::TestReadme::test_every_product_appears_in_the_table` | each pinned version appears | Still passes; Sentry's version is unchanged. |
| `tests/test_platform_examples.py`, `NATIVE = next(... tier == "native")` | first native entry in canonical sort order | Still passes: sorted by case-folded label the first native is `chatwoot`, before and after. Order-dependent, so worth re-confirming. |
| `tests/test_prop_readiness_states.py` and `tests/test_prop_secret_leakage.py`, `CONNECTOR = next(... auth_kind == "bearer")` | first bearer connector | Still passes: `mautic` sorts before `sentry`. Also order-dependent. |
| `tests/test_sidebar_layout.py` | builds a declared `sentry` entry inline | Still passes — it is a local fixture, not the shipped entry. Leave it, or retarget it at a key that is still declared so it does not mislead. |
| `registry.py` census message and the two roster comments | "the seven First_Batch", "the twelve Backlog_Twelve" | Prose, not assertions. Update with the frozensets. |

Validation rules 9 and 10 pass unchanged after the edit: eight probeable keys exactly matching
`FIRST_BATCH`, eleven declared keys exactly matching `BACKLOG_TWELVE`, nineteen entries, and the
four overlap memberships untouched (R20.8).

#### The Error_Bridge itself

```python
# errors.py
@dataclass(frozen=True, slots=True)
class Issue:
    id: str
    title: str
    origin: str            # "SaaS_Platform" | "Growth_OS" | "unknown"
    events: int
    first_seen: datetime
    last_seen: datetime

def list_unresolved(limit: int = 50) -> list[Issue]      # R20.4
def resolve(issue_id: str, *, actor_id: int) -> None     # R20.5
def render_issue_panel(entry) -> str                     # called from products.py
```

`list_unresolved` calls `GET /api/0/organizations/{org_slug}/issues/`, which applies a default
`is:unresolved` query ([Sentry API](https://docs.sentry.io/api/events/list-an-organizations-issues/)).
`resolve` calls `PUT /api/0/issues/{issue_id}/` with `{"status": "resolved"}` and records the acting
user identifier through `audit()`. The token is read from `SENTRY_AUTH_TOKEN` and needs issue read
and issue write scope — `event:read` and `event:write` in Sentry's scope vocabulary
([Auth Tokens](https://docs.sentry.io/account/auth-tokens)) — which R20.6 requires and which the
operator grants when creating the token. *Content from the Sentry documentation is paraphrased here;
no passage is reproduced.*

**Originating system.** Both systems report into one project (R20.1), so the issue list has to say
which one an issue came from. Sentry's `culprit` and `platform` fields are not reliable for this.
The design uses a Sentry **tag** written by each reporter — `system:saas` and `system:growth-os` —
set in each application's Sentry initialisation, and `origin` reads that tag, falling back to
`"unknown"` when the tag is absent (which is what every issue reported before this feature will
look like). Recording `"unknown"` honestly is better than guessing from a stack frame.

The Sentry token is redacted from every page, log line and error message with no new code: declaring
`SENTRY_AUTH_TOKEN` in `probe_secret_envs` puts it in `registry.secret_env_names()`, which
`safe._secret_values()` already reads on every call (R20.7, and the Sentry half of R22.2).

Both the page and the resolve action require Role_Rank `admin` or above (R20.9): the route carries
`Depends(require_admin)` from `products.py` plus the in-handler exact check against the entry's
recorded `route_min_role`, and the resolve form posts to a route carrying the same dependency.

### 15. Non-disclosure: the `safe.py` widening

R22.2 adds five variables to the secret-redaction set. Two of them are not secrets, which needs
saying out loud rather than papering over.

```python
FIRST_PARTY_SECRET_ENVS = (
    ...,                       # unchanged
    "SAAS_READONLY_DSN",       # a DSN carries a password: genuinely a secret
    "FX_RATE_API_KEY",         # empty by default; a secret when a keyed provider is configured
    "PAYOUT_SETTLEMENT_CURRENCY",   # not a secret
    "REF_USER_RATE_PCT",            # not a secret
)

#: Non-secret first-party variable NAMES that safe_detail may render. Names are declared in
#: source and already public; values never are.
DECLARED_FIRST_PARTY_ENVS = (
    "SAAS_READONLY_DSN", "FX_RATE_BASE_URL", "FX_RATE_API_KEY",
    "PAYOUT_SETTLEMENT_CURRENCY", "REF_USER_RATE_PCT", "SENTRY_ORG_SLUG",
)
```

Adding the two non-secrets is harmless, and the reason is structural: `_secret_values()` skips any
value shorter than `_MIN_REDACTABLE = 6`, and `"INR"` and `"20"` are three and two characters. They
can never be redacted at their real values, and the membership future-proofs the case where someone
sets something long. Redacting the FX base URL and the DSN from logs is a straightforward win.

**One change is required, not optional.** `safe._check_var` admits a name only if it is in
`registry.declared_env_names()` once the registry is non-empty — and the registry is non-empty now.
So `safe_detail(Reason.NOT_CONFIGURED, check_vars=["SAAS_READONLY_DSN"])` raises `UnsafeDetail`
today. `_permitted_names()` must return the union of `registry.declared_env_names()` and
`DECLARED_FIRST_PARTY_ENVS`, or every new component that wants to tell an operator which variable to
set will crash instead. This is the kind of defect that only shows up on the unhappy path, which is
the path an operator is on when they read the message.

## Data Models

### A constraint that shapes every migration below

`migrate.run()` executes **every** file in `growth_api/app/sql/` in sorted order on **every**
startup. That has two consequences this feature has to design around, and they are not obvious:

1. **Idempotency is not a nicety, it is the normal case.** A migration that double-applies its own
   backfill corrupts money on the second boot, not on some hypothetical replay. Every backfill below
   is guarded on the column being NULL.
2. **A column referenced by an earlier file can never be dropped.** `002` ends with
   `CREATE OR REPLACE VIEW affiliate_stats AS ... sum(amount_inr) ...`. Dropping `amount_inr` makes
   `002` fail to execute, which makes `migrate.run()` raise, which makes the application fail to
   start. So the multi-currency change is strictly additive, and `affiliate_stats` is redefined by a
   later file whose definition wins because it runs after `002` in the same transaction.

That second point decides the whole shape of the money migration. *Alternative considered: replace
`amount_inr` with `amount_minor` and drop the old column.* It is the clean version and it is
unreachable without editing an applied file's meaning, which the steering document forbids and which
`migrate.py` would punish with a startup crash.

### Migration order

Six new files. Views come last because they reference columns from every earlier file.

| File | Contents | Must run after |
| --- | --- | --- |
| `005_money_multicurrency.sql` | `inr_to_minor()`, minor-unit and currency columns on `payments`, `commissions`, `payouts`, guarded backfill, currency CHECKs | — |
| `006_commission_integrity.sql` | drop `commissions_payment_id_status_key`, two partial unique indexes, `adjustment_reason`, `provisional`, `deferred_commissions`, `deferred_refunds` | 005 |
| `007_saas_ingest.sql` | `product_events.event_id` + unique index, `ingest_dead_letters`, `reconciliation_divergences` | — |
| `008_linking_and_tokens.sql` | `link_registry`, `classification_history`, `creator_tokens`, `affiliates.kind` | — |
| `009_fx_and_crm.sql` | `fx_rates`, `crm_links` | 005 |
| `010_views.sql` | `affiliate_stats` redefined over minor units, `creator_commission_rows`, `reconciliation_open` | all of the above |

### 005 — the money representation

```sql
-- Half-away-from-zero, which is what Python's ROUND_HALF_UP does for both signs, and what
-- PostgreSQL's round(numeric) does. The two sides of this migration therefore agree on ties.
CREATE OR REPLACE FUNCTION inr_to_minor(v NUMERIC) RETURNS BIGINT
  LANGUAGE sql IMMUTABLE STRICT AS $$ SELECT round(v * 100)::bigint $$;

ALTER TABLE payments
  ADD COLUMN IF NOT EXISTS amount_minor BIGINT,
  ADD COLUMN IF NOT EXISTS currency     CHAR(3);

ALTER TABLE commissions
  ADD COLUMN IF NOT EXISTS amount_minor     BIGINT,        -- Settlement_Currency
  ADD COLUMN IF NOT EXISTS amount_currency  CHAR(3),
  ADD COLUMN IF NOT EXISTS base_minor       BIGINT,        -- Settlement_Currency base
  ADD COLUMN IF NOT EXISTS src_amount_minor BIGINT,        -- source currency
  ADD COLUMN IF NOT EXISTS src_base_minor   BIGINT,
  ADD COLUMN IF NOT EXISTS src_currency     CHAR(3),
  ADD COLUMN IF NOT EXISTS fx_rate          NUMERIC(20,10),
  ADD COLUMN IF NOT EXISTS fx_source        TEXT,
  ADD COLUMN IF NOT EXISTS fx_observed_at   TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS fx_rate_date     DATE;

ALTER TABLE payouts
  ADD COLUMN IF NOT EXISTS gross_minor BIGINT,
  ADD COLUMN IF NOT EXISTS tds_minor   BIGINT,
  ADD COLUMN IF NOT EXISTS net_minor   BIGINT,
  ADD COLUMN IF NOT EXISTS currency    CHAR(3);

-- Guarded backfill. The NULL predicate is what makes repeated application a no-op (R7.4),
-- and migrate.run() applies this file on every startup, so it runs constantly.
UPDATE payments SET amount_minor = inr_to_minor(amount_inr), currency = 'INR'
 WHERE amount_minor IS NULL;
UPDATE commissions SET amount_minor     = inr_to_minor(amount_inr),
                       base_minor       = inr_to_minor(base_inr),
                       src_amount_minor = inr_to_minor(amount_inr),
                       src_base_minor   = inr_to_minor(base_inr),
                       amount_currency  = 'INR', src_currency = 'INR'
 WHERE amount_minor IS NULL;
UPDATE payouts SET gross_minor = inr_to_minor(gross_inr),
                   tds_minor   = inr_to_minor(tds_inr),
                   net_minor   = inr_to_minor(net_inr),
                   currency    = 'INR'
 WHERE gross_minor IS NULL;

ALTER TABLE commissions ALTER COLUMN amount_minor SET NOT NULL;  -- safe: backfill above
-- ... and the same for the other NOT NULL promotions, each after its own backfill.

ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_currency_mirror;
ALTER TABLE commissions ADD  CONSTRAINT commissions_currency_mirror
  CHECK (amount_currency <> 'INR' OR amount_inr = amount_minor::numeric / 100);
```

Every migrated row gets currency INR (R7.2), the minor-unit integer is the rupee value times 100
rounded half-up (R7.3), and repeated application leaves every value equal to the first application's
result (R7.4) because of the NULL guards. Totals are preserved exactly (R7.7): multiplying a
`NUMERIC(12,2)` by 100 and rounding is lossless for a value already at two decimal places, so the
sum of the minor-unit column equals the sum of the old column times 100 with no residue.

**`amount_inr` is retained and kept truthful for INR rows.** It holds the Settlement_Currency amount
in major units, the minor-unit column is the authority, and `commissions_currency_mirror` ties them
together whenever the settlement currency is INR — so for the only currency the legacy column can
express, the two cannot drift. The CHECK uses the `DROP CONSTRAINT IF EXISTS` then `ADD` pattern
`002` already uses for `drafts_kind_check`, which is how a CHECK is made idempotent.

Keeping `amount_inr` NOT NULL and populated has a second benefit worth naming: `dashboard.py`, the
weekly report in `main.py` and `002`'s own `affiliate_stats` all read it, and none of them has to
change for this migration to be safe. They change in `010` because they *should* read minor units,
not because they would otherwise break.

### 006 — commission integrity

This is the R10.3 fix, and it is the most consequential schema change in the feature.

**The existing constraint is wrong for the invariant it looks like it enforces.**
`UNIQUE (payment_id, status)` permits one row per status, so a single payment can carry a `pending`,
a `payable` **and** a `paid` commission simultaneously — three live rows, three claims on the same
revenue. The Python guard in `on_payment` (`ON CONFLICT DO NOTHING RETURNING` on `payments`, return
early) hides this in the normal flow and does nothing about a row inserted by a retry sweep, a
backfill or a future code path.

```sql
-- The composite constraint has to go; see "why" below.
ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_payment_id_status_key;

ALTER TABLE commissions
  ADD COLUMN IF NOT EXISTS adjustment_reason TEXT,
  ADD COLUMN IF NOT EXISTS provisional       BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE commissions DROP CONSTRAINT IF EXISTS commissions_adjustment_reason_check;
ALTER TABLE commissions ADD  CONSTRAINT commissions_adjustment_reason_check
  CHECK ( (status = 'adjustment') = (adjustment_reason IS NOT NULL)
          AND (adjustment_reason IS NULL
               OR adjustment_reason IN ('refund_clawback','rate_correction')) );

-- R10.3, R3.3: at most one live commission per payment.
CREATE UNIQUE INDEX IF NOT EXISTS uq_commissions_live_payment
  ON commissions (payment_id)
  WHERE status IN ('pending','payable','paid');

-- R11.3: at most one adjustment per payment per reason, which keeps a refund clawback and a
-- rate correction on the same payment from colliding.
CREATE UNIQUE INDEX IF NOT EXISTS uq_commissions_adjustment
  ON commissions (payment_id, adjustment_reason)
  WHERE status = 'adjustment';
```

**How the partial index coexists with the adjustment rows R11.2 requires.** An adjustment carries
`status = 'adjustment'`, which is outside `uq_commissions_live_payment`'s predicate. So a negated
adjustment for an already-paid commission is insertable while the `paid` row still exists — which is
exactly what R11.2 needs, because the `paid` row must survive as the record of what was actually
paid, and the adjustment is a separate row that deducts from the next payout. The two indexes
partition the status space cleanly: `pending`, `payable` and `paid` are the live set and admit one
row per payment; `adjustment` is the correction set and admits one row per payment per reason;
`clawed_back` is in neither, which is correct because `on_refund` only ever *updates* a row into that
status and never inserts one, so no duplicate can arise.

A status transition stays legal under the live index: `pending → payable → paid` keeps exactly one
row inside the predicate at every step, and `pending → clawed_back` removes it.

**Why the composite constraint cannot simply be kept alongside.** `UNIQUE (payment_id, status)`
permits one `adjustment` row per payment — full stop, regardless of reason. R11.2 produces a refund
clawback adjustment and R9.5 produces a rate-correction adjustment, and a payment can need both: a
provisional commission is recomputed when a link is confirmed, and the payment is refunded a month
later. With the composite constraint in place the second insert collides, and because `on_refund`
uses `ON CONFLICT DO NOTHING`, it would be **silently dropped**. A creator would keep money the
business refunded, with no error anywhere. That is why the constraint is dropped rather than
retained, and it is the single most important line in this migration.

Dropping it is safe under replay: `002`'s `CREATE TABLE IF NOT EXISTS` does not re-add an inline
constraint to an existing table, and on a fresh database `002` creates it and `006` drops it in the
same transaction. `ON CONFLICT DO NOTHING` with no conflict target continues to work, because with
no target specified PostgreSQL catches a unique violation from any index, partial ones included —
the insert in `on_refund` simply has to set `adjustment_reason = 'refund_clawback'` so it lands in
the right partial index.

```sql
CREATE TABLE IF NOT EXISTS deferred_commissions (
  payment_id  TEXT PRIMARY KEY,
  user_email  TEXT NOT NULL,
  reason      TEXT NOT NULL CHECK (reason IN ('no_relationship','fx_unavailable')),
  attempts    INTEGER NOT NULL DEFAULT 0,
  last_error  TEXT,
  created_at  TIMESTAMPTZ DEFAULT now(),
  resolved_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS deferred_refunds (
  payment_id  TEXT PRIMARY KEY,
  refunded_at TIMESTAMPTZ NOT NULL,
  created_at  TIMESTAMPTZ DEFAULT now(),
  applied_at  TIMESTAMPTZ
);
```

Both are keyed on `payment_id`, so a repeated delivery of the same late event updates nothing and
inserts nothing — the deferral mechanism inherits the same idempotency as the commission it is
standing in for.

### 007 — ingest

```sql
ALTER TABLE product_events
  ADD COLUMN IF NOT EXISTS event_id      TEXT,
  ADD COLUMN IF NOT EXISTS source        TEXT NOT NULL DEFAULT 'webhook'
                                         CHECK (source IN ('webhook','backfill','manual')),
  ADD COLUMN IF NOT EXISTS source_ts     TIMESTAMPTZ,   -- the SaaS row timestamp, for R5.6
  ADD COLUMN IF NOT EXISTS id_mismatch   BOOLEAN NOT NULL DEFAULT false;

-- Partial, so the pre-feature rows (which have no Event_Id) do not all collide on NULL.
CREATE UNIQUE INDEX IF NOT EXISTS uq_product_events_event_id
  ON product_events (event_id) WHERE event_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS ingest_dead_letters (
  id         BIGSERIAL PRIMARY KEY,
  received_at TIMESTAMPTZ DEFAULT now(),
  reason     TEXT NOT NULL,
  event_name TEXT,
  body       TEXT NOT NULL,          -- the raw payload, truncated to 64 KiB
  resolved_at TIMESTAMPTZ,
  resolved_by BIGINT REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS reconciliation_divergences (
  id          BIGSERIAL PRIMARY KEY,
  observed_at TIMESTAMPTZ DEFAULT now(),
  measure     TEXT NOT NULL,
  range_start DATE NOT NULL,
  range_end   DATE NOT NULL,
  saas_value  NUMERIC(20,4),
  growth_value NUMERIC(20,4),
  currency    CHAR(3),               -- set for payment_total_* measures, else NULL
  resolved_at TIMESTAMPTZ,
  resolved_by BIGINT REFERENCES users(id),
  note        TEXT
);
```

`id_mismatch` is the recorded form of the Event_Id verification decision. Growth_OS recomputes the
Event_Id from the payload fields and compares it to the supplied one; on a mismatch it **accepts the
event** and sets the flag, rather than rejecting. Accepting is the right trade: the unique index and
`uq_commissions_live_payment` already hold the money invariant, so a drifted id cannot double-pay,
while rejecting would drop a real payment event over a formatting difference between two
repositories. The flag makes the drift visible on the reconciliation page instead of silent.

Rejections other than a signature failure land in `ingest_dead_letters` with the raw payload and the
reason (R3.6), readable by an admin at `/admin/reconciliation`. Signature failures do not: a request
that fails HMAC verification is unauthenticated and writing its body to a table an admin reads turns
the dead-letter store into an unauthenticated write endpoint.

### 008 — linking, classification and tokens

```sql
ALTER TABLE affiliates
  ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'creator'
                                CHECK (kind IN ('creator','user_referrer')),
  ADD COLUMN IF NOT EXISTS saas_account_id TEXT;    -- confirmed link, mirrored for joins

CREATE TABLE IF NOT EXISTS link_registry (
  id            BIGSERIAL PRIMARY KEY,
  affiliate_id  BIGINT NOT NULL REFERENCES affiliates(id),
  account_id    TEXT NOT NULL,
  state         TEXT NOT NULL CHECK (state IN ('proposed','confirmed','rejected')),
  proposed_by   TEXT,                  -- 'email_match' | 'admin' | 'creator'
  confirmed_at  TIMESTAMPTZ,
  confirmed_by  BIGINT REFERENCES users(id),
  confirm_token TEXT,                  -- the Creator_Token used, for the creator path (R9.8)
  confirm_ip_hash TEXT,
  created_at    TIMESTAMPTZ DEFAULT now()
);

-- R9.6, both directions, as constraints rather than as code.
CREATE UNIQUE INDEX IF NOT EXISTS uq_link_affiliate_confirmed
  ON link_registry (affiliate_id) WHERE state = 'confirmed';
CREATE UNIQUE INDEX IF NOT EXISTS uq_link_account_confirmed
  ON link_registry (account_id)   WHERE state = 'confirmed';

CREATE TABLE IF NOT EXISTS classification_history (
  id          BIGSERIAL PRIMARY KEY,
  account_id  TEXT NOT NULL,
  was         TEXT,
  now_is      TEXT NOT NULL,
  actor_id    BIGINT REFERENCES users(id),
  actor_note  TEXT,
  changed_at  TIMESTAMPTZ DEFAULT now()
);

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
CREATE UNIQUE INDEX IF NOT EXISTS uq_creator_tokens_active
  ON creator_tokens (affiliate_id) WHERE revoked_at IS NULL;

-- One-time adoption of the existing single-column tokens, guarded so replay is a no-op.
INSERT INTO creator_tokens (affiliate_id, token)
SELECT a.id, a.token FROM affiliates a
 WHERE a.token IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM creator_tokens t WHERE t.token = a.token);
```

`uq_creator_tokens_active` is what makes R16.1 structural: at most one unrevoked token per
affiliate, so a rotation that failed to revoke the old token cannot commit.

### 009 — FX cache and CRM links

```sql
CREATE TABLE IF NOT EXISTS fx_rates (
  base        CHAR(3) NOT NULL,
  quote       CHAR(3) NOT NULL,
  rate_date   DATE    NOT NULL,
  rate        NUMERIC(20,10) NOT NULL CHECK (rate > 0),
  source      TEXT    NOT NULL,
  observed_at TIMESTAMPTZ NOT NULL,
  fetched_at  TIMESTAMPTZ DEFAULT now(),
  PRIMARY KEY (base, quote, rate_date)
);
```

`CHECK (rate > 0)` is deliberate: a zero or negative rate reaching this table would produce a zero
or sign-flipped commission, and the database is the last place that can refuse it. `crm_links` is as
given in §13.

### 010 — views

`affiliate_stats` is redefined over the minor-unit columns, which satisfies R7.6 and supersedes the
`002` definition because `010` sorts after `002`. The redefinition keeps every existing column name
and adds `*_minor` siblings, so `dashboard.py`, `main.py`'s weekly report and
`/admin/affiliates` continue to read the names they read today while the new portal reads minor
units.

Two new views support the portal and the reconciliation page, and both exist so `scope.py` issues
one query per panel rather than assembling rows in Python:

- `creator_commission_rows` — one row per commission with the base and resulting Money_Amount in
  both currencies, the rate, the status, the payout it settled under, and the referred account's
  signup date and current plan. Carries `affiliate_id` so every read through it is predicated.
- `reconciliation_open` — unresolved divergence rows plus the count the dashboard KPI reads (R5.5).

Neither view masks an email. Masking is `mask.py`'s job and happens in `scope.py` on the way out,
because the same view feeds the admin area, which legitimately shows the unmasked address (R17.6).

### The webhook payload schema

One envelope for every event. Fields marked * are required on every payload; the rest are
per-event and validated by the table that follows.

```json
{
  "event_id": "9f2c...e41",
  "event": "payment_succeeded",
  "email": "user@example.com",
  "source_ts": "2026-11-02T09:14:22.481Z",
  "props": {
    "payment_id": "pay_QmX1k9ab",
    "amount_minor": 249900,
    "currency": "INR",
    "plan": "pro_monthly",
    "paid_at": "2026-11-02T09:14:21.900Z"
  }
}
```

| Field | Type | Required | Note |
| --- | --- | --- | --- |
| `event_id`* | string, hex digest | yes (R3.1) | deterministic over the source row change |
| `event`* | string | yes | one of the twelve names, or an unknown name parked under R2.7 |
| `email`* | string | yes | lower-cased by Event_Ingest before storage |
| `source_ts`* | RFC 3339 | yes | the SaaS row timestamp; drives the delivery-lag measure (R5.6) |
| `props.payment_id` | string | `payment_succeeded`, `refunded` | R2.3, R2.4 |
| `props.amount_minor` | integer | `payment_succeeded` | minor units; never a float, because a float cannot represent 0.07 exactly |
| `props.currency` | string, 3 letters | `payment_succeeded` | 422 when absent or not ISO 4217 (R2.8) |
| `props.plan` | string | `payment_succeeded` | R2.3, R21.3 |
| `props.paid_at` | RFC 3339 | `payment_succeeded` | R2.3 |
| `props.refunded_at` | RFC 3339 | `refunded` | R2.4, R21.1 |
| `props.ref_code` | string | optional on `signed_up` | recorded (R2.5) |
| `props.referrer_account_id` | string | optional on `signed_up`; required on `referral_linked` | R2.5, R2.6 |
| `props.referred_account_id` | string | `referral_linked` | R2.6 |
| `props.relationship_created_at` | RFC 3339 | `referral_linked` | R2.6; decides R3.5 and R10.4 |
| `props.attributed_at` | RFC 3339 | optional on `signed_up` | R2.5, R21.4 |
| `props.trial_start`, `props.trial_end` | RFC 3339 | `trial_started`, `trial_ended` | R21.5 |
| `props.last_active_at` | RFC 3339 | `last_active` | R21.6; replaces the ten-day event-absence churn heuristic in `NUDGE_SQL` |
| `props.account_id` | string | optional on any event | links the event to a SaaS account where the email is not the key |

**`amount_minor` and `currency` rather than `amount_inr`.** The existing `/events` contract sends
`props.amount_inr`. Event_Ingest accepts both for one release: `amount_minor` plus `currency` when
present, and `amount_inr` read as `from_major(Decimal(value), "INR")` when not. Accepting the legacy
shape is not generosity, it is the only way the ingest change can deploy before the SaaS triggers
without a window in which live payments 422. The legacy branch is removed once the triggers are
sending the new shape, and `tests/test_growth.py` — which posts `amount_inr` throughout — is the
thing that keeps the legacy branch honest until then.

**No PAN, ever.** `props` has no PAN field and `Readonly_View` exposes none. The creator PAN
indicator and payout method are sourced only from the Growth_OS admin area (R21.7, R21.8), which is
why `affiliates.pan_provided` stays a boolean and no PAN value is stored anywhere in either system.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a
system — essentially, a formal statement about what the system should do. Properties serve as the
bridge between human-readable specifications and machine-verifiable correctness guarantees.*

Twenty-nine properties survive the redundancy reflection, down from the sixty-odd that a literal
reading of the acceptance criteria would produce. The reflection merged, among others: the duplicate
live-commission invariant stated in both R3.3 and R10.3; the seven separate classification and rate
criteria, which are one function; the three migration criteria, which are three assertions about one
run; and the four role-enforcement criteria scattered across Requirements 9, 12, 16 and 20, which
are one statement about a route table.

Each property is implemented by exactly one property-based test at a minimum of 100 iterations,
tagged with its number so a failing test points back here. Acceptance criteria classified as
EXAMPLE, INTEGRATION or SMOKE in the prework are covered by the Testing Strategy section instead,
and are named there.

### Property 1: Signature verification admits exactly the correctly signed bodies

*For any* request body and any signature value, Event_Ingest accepts the request when and only when
the signature equals the HMAC-SHA256 digest of those exact bytes under `PRODUCT_WEBHOOK_SECRET`. A
rejected request leaves Event_Store unchanged and writes no dead-letter row.

**Validates: Requirements 1.2, 1.3**

### Property 2: A rejected payload is recorded once, and nothing downstream happens

*For any* event name in the vocabulary and any proper subset of that event's required fields —
including fields present but empty, null, blank or of the wrong type — Event_Ingest responds 422,
writes exactly one dead-letter row carrying the reason, and leaves the commission row count
unchanged.

**Validates: Requirements 2.3, 2.4, 3.6**

### Property 3: An unrecognised currency code is refused everywhere it is read

*For any* string that is not a three-letter code present in the ISO 4217 table, both
`money.parse_currency` and a `payment_succeeded` payload carrying it are rejected; *for any* code
that is present, both accept it.

**Validates: Requirements 2.8, 6.3**

### Property 4: Every supplied payload field round-trips out of Event_Store

*For any* event name and any subset of that event's optional and required fields carrying arbitrary
values, each supplied value is readable back out of `product_events` unchanged, and no field
resembling a PAN is stored.

**Validates: Requirements 2.5, 2.6, 21.1, 21.2, 21.3, 21.4, 21.5, 21.6, 21.8**

### Property 5: An unknown event name is parked, never dispatched

*For any* string that is not one of the twelve recognised event names — including near-misses that
differ only in case, carry a trailing dot, or are a prefix of a recognised name — Event_Ingest
responds 202, writes one Event_Store row, and leaves the commission row count unchanged.

**Validates: Requirements 2.7**

### Property 6: At most one live commission per payment, under any sequence of operations

*For any* sequence drawn from {deliver `payment_succeeded`, run the payout promotion, deliver
`payment_succeeded` again, deliver `refunded`, run the deferred-commission retry}, the number of
commission rows for that payment identifier with status in `pending`, `payable` or `paid` is at most
one, and every delivery after the first returns 200 with the Event_Store row count for that
Event_Id still equal to one. *For any* accepted payload, a connection opened after the response has
returned sees the Event_Store row, so the commit precedes the response.

**Validates: Requirements 1.4, 3.2, 3.3, 10.3**

### Property 7: Late events converge on the in-order result

*For any* interleaving, with repeats, of a `payment_succeeded`, a `refunded` and a `referral_linked`
event for one payment, the final commission state equals the state produced by delivering the same
three events in timestamp order. A commission exists exactly when the relationship creation
timestamp precedes the payment timestamp, and carries status `flagged` when it does not. *For any*
pair of first-payment and payment timestamps, a commission exists only when the payment falls within
`AFF_RECURRING_MONTHS` calendar months of the first non-refunded payment — generated across month
ends and 29 February, which is where the retired 30.5-day approximation was wrong. *For any*
account identifier, including case and whitespace variants, a referrer equal to the payer yields a
relationship with status `rejected` and reason `self-referral`, and no commission row.

**Validates: Requirements 3.4, 3.5, 10.4, 10.5, 10.6**

### Property 8: Money text round-trips, and renders at the recorded exponent

*For any* `Money` value — any signed 64-bit minor-unit count and any currency in the table —
`parse_money(format_money(m))` equals `m`, the formatted text carries exactly that currency's
Minor_Unit_Exponent fractional digits, and the displayed text contains the currency code or its
symbol.

**Validates: Requirements 6.4, 6.5, 6.8**

### Property 9: A commission row explains itself

*For any* source Money_Amount, rate and exchange rate, the commission row satisfies: the resulting
source amount equals the rate applied to the source base at the documented rounding; the settlement
amount equals the source result converted at the stored rate; and the three Fx_Rate_Record columns
are non-NULL exactly when the source currency differs from Settlement_Currency.

**Validates: Requirements 6.6, 10.7**

### Property 10: The money migration is idempotent and conserves every total

*For any* pre-migration set of `payments`, `commissions` and `payouts` rows, and *for any* number of
applications n ≥ 1, every minor-unit value equals the value produced by the first application, every
migrated row carries currency INR, `inr_to_minor` agrees with Python's `ROUND_HALF_UP` on every tie
including negative ties, the sum of each minor-unit column equals the pre-migration sum of its
major-unit column multiplied by one hundred, and the `affiliate_stats` pending, payable and paid-out
totals equal those sums computed independently from the minor-unit columns.

**Validates: Requirements 7.2, 7.3, 7.4, 7.6, 7.7, 22.6**

### Property 11: Classification and rate follow the registry, never an email match

*For any* `link_registry` state containing proposed, confirmed and rejected rows, and any affiliate
configuration, a referrer classifies as Creator_Referrer if and only if a confirmed row exists for
that account; the applied rate is `rate_override` when present, else the `AFF_TIERS` rate for the
active paid count, else `REF_USER_RATE_PCT`; a commission for an unmatched referrer is marked
provisional; and an email match between `affiliates.email` and an account changes none of the above.

**Validates: Requirements 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 9.1, 9.2, 9.4**

### Property 12: Adjustments are conserved, bounded and do not collide

*For any* set of commissions, *for any* number of deliveries of one `refunded` event, and with or
without a pre-existing `rate_correction` adjustment on the same payment: at most one
`refund_clawback` adjustment exists per payment, its amount is the exact negation of the paid
commission, any pre-existing `rate_correction` row survives untouched, and confirming a link over
provisional commissions produces exactly one `rate_correction` adjustment per commission whose
amount plus the original equals the creator-rate amount.

**Validates: Requirements 9.5, 11.2, 11.3**

### Property 13: Refund and promotion land every row in its documented status

*For any* set of commissions with generated ages, payout references and payment refund states, and
any set of referral rewards: a refund sets a `pending` or `payable` commission with no payout to
`clawed_back`; a commission younger than `AFF_HOLD_DAYS` stays `pending`; the set promoted to
`payable` equals exactly those older than `AFF_HOLD_DAYS` whose payment carries no refund timestamp;
and a `pending` or `ready` reward becomes `void`.

**Validates: Requirements 11.1, 11.4, 11.5, 11.6**

### Property 14: Creator row isolation

*For any* pair of distinct affiliates each holding generated referral, commission and payout rows,
the Creator_Portal page rendered for the first affiliate's Creator_Token contains no value drawn
from the second affiliate's rows.

**Validates: Requirements 15.4, 22.5**

### Property 15: A token that is not an active token reveals nothing

*For any* string that is not the active Creator_Token of an existing affiliate — a random string, an
active token with one character altered, a revoked token, the empty string, a token containing path
characters — the Creator_Portal responds 404 and the body contains no affiliate field value.

**Validates: Requirements 15.5, 16.2**

### Property 16: Email_Mask discloses at most the first character

*For any* string, the Email_Mask output's local part equals the input local part's first character
followed by the fixed replacement run, so its length is exactly `1 + len(REPLACEMENT)` regardless of
the input's length; the domain is retained unchanged; and a degenerate input — `None`, the empty
string, a value with no `"@"`, a value with an empty local part — yields the constant replacement run
with no domain.

**Validates: Requirements 17.1, 17.2, 17.3, 22.7**

### Property 17: One Twenty person per email, under any delivery order or letter case

*For any* sequence of profile and subscription changes for one email address, including repeats and
arbitrary case variations of that address, exactly one `crm_links` row and exactly one Twenty person
record exist for it, and that record carries the name and subscription state from the last change in
the sequence.

**Validates: Requirements 19.1, 19.2, 19.3, 19.4**

### Property 18: Reconciliation reports exactly the measures that differ, and writes nothing else

*For any* pair of (SaaS totals, Growth_OS totals) over a bounded range, the divergence rows written
name exactly the measures whose values differ — none for an equal measure, one per differing measure,
each carrying the measure name, both values and the range — and the `payments`, `commissions` and
`payouts` tables are byte-identical to their pre-run state. The recorded delivery lag equals the
ingest timestamp minus the source timestamp, including a negative value under clock skew rather than
a clamped or dropped one. The dashboard displays the unresolved divergence count, excluding resolved
rows. *For any* subset of the six measures made to fail, each refusal is recorded and the remaining
measures still produce their rows. Repeating a Backfill over the same range leaves the Event_Store
row count for that range unchanged.

**Validates: Requirements 4.5, 5.2, 5.4, 5.5, 5.6, 5.7**

### Property 19: Clicks cannot move money

*For any* click set, including the empty set, and *for any* value of `AFF_COOKIE_DAYS`, the
commission created for a given relationship and payment is identical; a signup carrying a code with
no corresponding relationship produces no commission-bearing attribution; and no attribution ever
carries the retired `no matching click within window` flag reason, while the self-referral and
disposable-domain reasons still fire.

**Validates: Requirements 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 13.7**

### Property 20: The portal renders every documented row and field

*For any* affiliate holding generated referral, commission and payout rows, the rendered
Creator_Portal page contains all ten retained displays; one row per referred account carrying the
masked email, signup date, current plan and commission total; one row per commission carrying the
date, base Money_Amount, rate applied, resulting Money_Amount and status; the source amount,
settlement amount and rate for exactly those commissions carrying an Fx_Rate_Record; and, for each
payout, the commissions that payout settled.

**Validates: Requirements 14.1, 14.2, 14.3, 14.4, 14.5, 17.4**

### Property 21: The portal discloses no forbidden figure, no full address and no session

*For any* affiliate holding generated data, the rendered Creator_Portal page matches none of the
compliance gate's profit, return or win-rate patterns; contains no referred user's full email
address verbatim; and the response sets no session cookie and leaves the `sessions` row count
unchanged.

**Validates: Requirements 14.7, 17.5, 18.2**

### Property 22: Every query Scoped_Accessor issues carries the resolved affiliate identifier

*For any* resolved scope and any accessor method, including `payout_commissions` called with a
payout identifier belonging to a different affiliate, the SQL the accessor emits carries the bound
affiliate identifier among its parameters, and a foreign payout identifier returns zero rows.

**Validates: Requirements 15.2, 15.3**

### Property 23: Exactly one Creator_Token is active, at every point in any lifecycle

*For any* sequence of issue, rotate and revoke operations, and any status transitions among
`invited`, `active`, `paused`, `terminated` and `declined`: at most one unrevoked token exists per
affiliate; every issued token decodes to at least twenty-four random bytes; a rotation queues exactly
one pending draft containing the new token and not the revoked one; a revocation records the actor,
the reason and the timestamp; an unrevoked token still resolves at any simulated age; and after a
move to `terminated` or `declined` no token of that affiliate resolves.

**Validates: Requirements 16.1, 16.3, 16.4, 16.5, 16.6, 16.7**

### Property 24: Payouts are built in Settlement_Currency, once per period, with TDS at the threshold

*For any* set of commissions across mixed source currencies, any financial-year payout history and
any combination of `pan_provided` and `payout_method`: every payout row carries Settlement_Currency
and a gross equal to the sum of the settlement minor units; at most one payout row exists per
affiliate and period however many times the run is repeated; TDS equals `TDS_RATE` times the current
gross exactly when the financial-year gross plus the current gross exceeds `TDS_THRESHOLD_INR` and
is zero when it does not; the row is `held` with a recorded reason exactly when the PAN indicator or
the payout method is missing; and the recorded statement satisfies `net = gross − tds`.

**Validates: Requirements 6.7, 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.9**

### Property 25: Every route this feature adds enforces its recorded minimum role

*For any* route added by this feature and *for any* of the four Role_Rank roles, access is granted
when and only when the role's rank meets the route's recorded minimum, with the Creator_Portal as
the single exception — it carries no role dependency and resolves access through Scoped_Accessor
instead.

**Validates: Requirements 9.9, 12.8, 16.8, 18.4, 18.5, 20.9**

### Property 26: No declared credential value reaches a page, a log record or an error detail

*For any* value assigned to any variable in the redaction set — including the Sentry token, the
read-only DSN and the FX key — no admin page body, no log record emitted through any handler, and no
`safe_detail` output contains that value; each instead contains the fixed redaction marker, and
every variable *name* in the first-party declared set is renderable by `safe_detail` without raising.

**Validates: Requirements 20.7, 22.2, 22.3**

### Property 27: Confirmed links form a partial bijection, and classification changes replay

*For any* sequence of link confirmation attempts, including conflicting ones: every affiliate holds
at most one confirmed account and every account at most one confirmed affiliate; the Unmatched_Queue
contains exactly the distinct referrers with no confirmed link, each row showing the referrer
identifier, code, referred count, provisional total and any proposed link; replaying
`classification_history` reproduces every intermediate classification and the final one; and a
confirmation arriving through Creator_Portal records the Creator_Token used, the confirmation
timestamp and a hash of the request source address.

**Validates: Requirements 8.8, 9.3, 9.6, 9.7, 9.8**

### Property 28: The Error_Bridge renders every issue field, and is honest about origin

*For any* list of issues returned by Shared_Sentry_Project, the rendered page contains each issue's
title, originating system, event count, first-seen timestamp and last-seen timestamp, HTML-escaped;
an issue carrying no system tag renders its origin as unknown rather than being attributed to either
system.

**Validates: Requirements 20.4**

### Property 29: CRM retry is bounded, and exhaustion does not stop the batch

*For any* pattern of Twenty CRM failures over a batch of records, the attempt count for each record
never exceeds `CRM_SYNC_MAX_ATTEMPTS`, the backoff delays are non-decreasing and bounded, each
exhausted record produces exactly one dead-letter row and one `failed` link row recording the final
outcome, and every record whose call succeeded is still synced.

**Validates: Requirements 19.5, 19.6**

## Error Handling

### The rule the whole feature follows

Money is involved, so the default on an unexpected condition is **record and defer**, never
*guess* and never *silently skip*. A deferred commission is visible, retryable and cannot be wrong;
a guessed one is invisible and permanent. Where deferral is not available — a malformed payload, a
refused credential — the default is to record enough for an operator to act and to continue with the
remaining work, so one bad record cannot stop a batch.

### Event_Ingest

| Condition | Status | Side effects |
| --- | --- | --- |
| Signature mismatch, or `PRODUCT_WEBHOOK_SECRET` unset | 401 | None. No Event_Store row, **no dead-letter row** — an unauthenticated request must not be able to write anything an admin reads. |
| Body over 64 KiB | 413 | One dead-letter row recording the size, body truncated. |
| Malformed JSON, missing `event`/`email`/`event_id` | 422 | One dead-letter row. |
| Missing per-event required field (R2.3, R2.4) | 422 | One dead-letter row naming the missing field. |
| Currency absent or outside ISO 4217 | 422 | One dead-letter row. |
| Unknown event name | 202 | Event_Store row written, no dispatch. Not an error. |
| Duplicate Event_Id | 200 | No new row, no dispatch. Not an error. |
| Event_Id does not match the recomputed digest | accepted | `id_mismatch` set; surfaced on the reconciliation page. |
| A dispatch handler raises after the Event_Store commit | 200 | Event_Store row survives; the failure is logged and a `deferred_commissions` row is written where the handler was the Commission_Engine. The event is never lost because of a failure downstream of it. |

That last row is the important one. The Event_Store commit happens first and separately, so a bug in
the commission path cannot cost the business the record that a payment occurred.

### Commission_Engine

| Condition | Behaviour |
| --- | --- |
| No FX rate available for the payment's currency and date | No commission row. `deferred_commissions` row with reason `fx_unavailable`. Retried hourly; alerted after `FX_DEFER_ALERT_HOURS`. |
| No referral relationship for the paying account | Payment recorded. `deferred_commissions` row with reason `no_relationship`. Resolved by a later `referral_linked`. |
| Relationship created after the first non-refunded payment | Commission created with status `flagged` and surfaced for admin review. Deliberately not deferred: the money is owed under some reading, and a human decides which. |
| `refunded` for an unknown payment | `deferred_refunds` row, applied when the payment arrives. |
| Affiliate status outside `active` or `paused` | Payment recorded, no commission. Not an error. |
| Retry attempt count exceeds `COMMISSION_RETRY_LIMIT` | The deferral stops being retried, keeps its `last_error`, and is listed on the admin reconciliation page. A silently abandoned deferral would be the worst outcome available. |

### The read-only path

A refused query, an unreachable host and an unset `SAAS_READONLY_DSN` all produce the same response
shape: a `safe_detail` message naming the variable to check, the refusal recorded, and the remaining
measures attempted (R4.5). Reconciliation reports partial results rather than failing whole, because
a partial comparison still finds divergence and a failed run finds none.

### Outbound products

`integrations.call_action` keeps the existing status mapping: 401 and 403 become 502 with "rejected
credentials or permissions", 429 becomes 503, other non-2xx become 502 with the status number,
unreachable becomes 502 with the exception's type name. No response body, header or origin appears
in any message — the guarantee `safe.py` exists to provide. CRM_Sync layers bounded exponential
backoff over that, and the Error_Bridge does not retry at all: an admin clicked a button and is
watching, so the honest answer is the failure.

### Fail-closed cases

Four places refuse rather than degrade, and each refusal is deliberate:

1. **An invalid registry aborts startup.** Unchanged behaviour, and the registry edit in §14 is
   exactly the kind of change it protects — a miscounted roster cannot reach a running process.
2. **A zero, negative or non-numeric FX rate is `RateUnavailable`,** and `fx_rates` refuses it at the
   database as well. A zero rate produces a zero commission, which looks like a legitimate result.
3. **`parse_money` raises on text it cannot parse** rather than returning zero. A money parser that
   returns a default on bad input is how a zero payout happens.
4. **`mask_email` returns the constant replacement for a degenerate input** rather than the input.
   Returning the input unchanged is precisely how a full address reaches a creator's page.

### Idempotency summary

Every repeatable operation in the feature and the mechanism that makes it safe:

| Operation | Mechanism |
| --- | --- |
| Webhook redelivery | `uq_product_events_event_id`, plus the deterministic Event_Id |
| Backfill re-run | the same Event_Id derivation, `ON CONFLICT DO NOTHING` |
| Commission creation | `uq_commissions_live_payment` |
| Refund clawback | `uq_commissions_adjustment` on `(payment_id, 'refund_clawback')` |
| Rate correction | `uq_commissions_adjustment` on `(payment_id, 'rate_correction')` |
| Payout run | `UNIQUE (affiliate_id, period)` |
| Money migration | `WHERE amount_minor IS NULL` guards, re-run on every startup |
| Token adoption | `NOT EXISTS` guard against `creator_tokens` |
| Link confirmation | `uq_link_affiliate_confirmed` and `uq_link_account_confirmed` |
| CRM person upsert | `crm_links` primary key on the lower-cased email |
| FX lookup | `fx_rates` primary key on `(base, quote, rate_date)` |

Nine of those eleven are database constraints. That is the intent: an idempotency rule written in
Python protects the call site it was written in, and a unique index protects every call site that
will ever exist.

## Testing Strategy

### Property-based testing is appropriate here, for most of the feature

The core of this feature is money arithmetic, text round-trips, a schema migration, status machines
and an access-control boundary. Every one of those is a pure function or a database operation with
clear input/output behaviour over a large input space, which is where property-based testing earns
its cost. The repository already runs Hypothesis across fourteen property test files, so the tooling
and conventions exist.

Property-based testing is *not* applied to three parts, and the prework classified them explicitly:

- **The SaaS-side plpgsql, the `Readonly_Role` grants and the trigger coverage.** These are another
  repository's declarative configuration. A hundred iterations of "is `rolbypassrls` false" finds
  nothing a single query does not. Covered by integration and smoke tests.
- **The 2000 ms response bound in R1.4.** Its value depends on the host, not the input. A latency
  assertion run a hundred times is a flake generator. Covered by one example test with a generous
  bound; the durability half of R1.4 is Property 6's territory.
- **Sentry's and Twenty's own API behaviour.** Testing that a remote service returns what its
  documentation says is testing someone else's code. The stubs assert the *requests* this code makes
  and the *rendering* of the responses, which is the part that is ours.

### Library and configuration

Hypothesis, already on the test dependency line (`pip install -r growth_api/requirements.txt pytest
httpx hypothesis`) and deliberately out of `growth_api/requirements.txt` so it never enters the
runtime image. Each property test:

- runs at a minimum of 100 iterations (`@settings(max_examples=100)`), raised where the state space
  warrants it and `deadline=None` where a database round trip is involved;
- carries a docstring tag naming the feature and the property, matching the existing house format:

```python
"""Property 14: Creator row isolation

Feature: saas-data-integration
Property 14: For any pair of distinct affiliates each holding generated referral, commission and
payout rows, the Creator_Portal page rendered for the first affiliate's Creator_Token contains no
value drawn from the second affiliate's rows.
Validates: Requirements 15.4
"""
```

- implements exactly one design property. Twenty-nine properties, twenty-nine property tests.

### Generators worth building once

Four shared strategies carry most of the feature and belong in a `tests/money_strategies.py` and
`tests/saas_strategies.py` alongside the existing `tests/nav_strategies.py`:

| Strategy | Must include |
| --- | --- |
| `money()` | zero, negatives, the signed 64-bit bounds, and all four exponent classes (INR/USD at 2, JPY at 0, BHD at 3) — the exponent classes are what make Property 8 real rather than an INR-only test |
| `email()` | unicode local parts, quoted local parts, multiple `@`, a local part made entirely of the replacement character, a single-character local part, the empty string and `None` — each is a way `mask_email` can return its input |
| `event_payload()` | every field in the envelope table, present-but-empty variants, wrong types, and near-miss event names |
| `affiliate_world()` | two or more affiliates with *disjoint, distinguishable* generated values, so Property 14 cannot pass by coincidence |

That last point is the one that decides whether Property 14 is worth having. If both affiliates can
draw the same referred email or the same commission amount, a leak of B's row into A's page is
indistinguishable from A's own data and the test passes while the defect ships. The strategy must
therefore assign each affiliate a disjoint value space — distinct email domains, distinct amount
ranges, distinct codes — and the test asserts on values that belong only to B.

### How the three requirement-mandated property tests are made checkable

R22.5, R22.6 and R22.7 each name a property and each has a reason it could fail to be checkable.

**R22.5 → Property 14 (isolation, R15.4).** Checkable because `portal.py` is a pure renderer: it
takes an accessor and returns a string, so the test can build two affiliates, render for one, and
assert on the returned markup with no HTTP client and no page scraping. The disjoint generators above
remove the false-negative risk. The one thing that could make it vacuous is rendering an empty page
for both affiliates, so the test also asserts that at least one of A's own values *is* present — a
property that passes on an empty string is not a property.

**R22.6 → Property 10 (migration invariance, R7.4).** Checkable because the migration is pure SQL
against a real PostgreSQL instance, which the test suite already requires. The test seeds generated
rows with major-unit values, runs `migrate.run()` n times, and compares. Running the real migration
rather than a re-implementation of it is what makes this meaningful; asserting that a Python copy of
the conversion is idempotent would prove nothing about the file that ships. The tie behaviour is
asserted directly against the database (`SELECT inr_to_minor(%s)`) rather than against a Python
reimplementation, because the agreement between PostgreSQL's `round` and Python's `ROUND_HALF_UP` is
the thing under test.

**R22.7 → Property 16 (masking bound, R17.2).** Checkable because `mask_email` is a total pure
function over strings, so the property is stated structurally — the output's local part *equals*
`input_local[:1] + REPLACEMENT` — rather than as a search for leaked substrings. A substring search
would produce a false pass on an input whose characters coincide with the replacement run; the
structural equality cannot.

### Example and integration tests

R22.4 names six scenarios that must be covered by tests; each gets a named example test alongside
the property that generalises it, because an example that fails tells you *which* case broke and a
property tells you only that one does.

| Scenario (R22.4) | Example test | Generalised by |
| --- | --- | --- |
| Commission creation | `test_commission_created_at_tier_rate` | Properties 9, 11 |
| Duplicate payment delivery | `test_second_delivery_creates_no_second_commission` | Property 6 |
| Refund clawback | `test_refund_clawbacks_a_payable_commission` | Property 13 |
| Clawback after payout | `test_refund_after_payout_writes_one_negated_adjustment` | Property 12 |
| TDS threshold crossing | `test_tds_deducted_only_once_the_fy_threshold_is_crossed` | Property 24 |
| Multi-currency commission | `test_usd_payment_produces_inr_commission_with_fx_record` | Properties 8, 9 |

Further example tests for criteria the prework classified as EXAMPLE, so that every acceptance
criterion has a named home:

| Criteria | Example test |
| --- | --- |
| R2.1, R2.2 | one case per event name, asserting acceptance and the expected dispatch |
| R4.3 | each `Readonly_View`'s column set equals the documented set |
| R4.4 | with `SAAS_READONLY_DSN` unset, both endpoints report not-configured naming that variable and touch no table |
| R5.1 | Backfill over a stubbed `Readonly_View` writes the expected Event_Store rows |
| R5.3 | the reconcile report names all six measures |
| R6.1, R6.2 | the money column pairs exist on all three tables with the expected types and nullability |
| R7.1, R22.9 | every new SQL file is numbered and declares `IF NOT EXISTS` or `CREATE OR REPLACE` — the existing generator in `test_prop_migrations_idempotent.py`, non-vacuous from this feature onward |
| R7.5 | the 001-004 digests are unchanged, and `migrate.run()` succeeds twice consecutively, which is what proves `002`'s view still compiles |
| R8.1 | classification reads `link_registry` and the relationship record, and never `clicks` |
| R12.7 | recording a settlement reference sets status `paid` and stores the reference, timestamp and acting user |
| R14.6 | the portal template interpolates from `product_facts.json` and holds no hardcoded claim string |
| R15.1, R15.6 | `portal.py`'s imports exclude `db`, and `scope.py` is the only module issuing creator-scoped SQL |
| R15.7 | the module docstring and README record row-level security as the upgrade path |
| R17.6 | the admin area shows the unmasked address to an admin and refuses below admin |
| R18.1 | `ROLE_RANK` equals the four documented pairs |
| R18.3 | every native registry entry's `route_min_role` ranks at or above `admin` |
| R19.7 | `catalog_violations()` returns empty with the two new write actions and their exemption reasons present |
| R20.2, R20.3 | the Sentry entry's tier, `memory_note` and `backlog_reason`, including the capacity figures |
| R20.5 | the stub received `PUT` with status resolved, and an audit row names the actor |
| R20.8 | the roster frozensets, the census size, the four overlap memberships, and GlitchTip's recorded withdrawal |
| R21.7 | `affiliates` holds the PAN indicator and payout method, both sourced from the admin area |
| R22.1 | every new variable has a placeholder in `.env.example` — the existing `TestEnvExample`, after regeneration |

Integration and smoke tests, which run against the live systems rather than in CI:

| Check | Requirements |
| --- | --- |
| Insert a SaaS row, assert a `product_events` row appears | 1.1, 3.1 |
| `pg_trigger` names the expected table set | 1.6 |
| `rolsuper` and `rolbypassrls` are both false | 4.1 |
| `has_table_privilege` is false for every write verb across every object, true for SELECT on the views | 4.2, 10.2 |
| The SaaS pull request contains only `.sql` files | 1.5, 4.6 |
| Each application's Sentry initialisation names the shared DSN and sets its system tag | 20.1 |
| The Sentry token holds `event:read` and `event:write` | 20.6 |
| The full suite passes against PostgreSQL | 22.8 |

### Existing tests this feature must update

Enumerated in §14 with the reason each one breaks. Three of them are not optional and should be done
before anything else in the task phase, because they fail the moment the registry changes and will
otherwise mask real failures: the two `test_all_seven_connectors_are_registered` copies, the
`ALLOWED`/`WRITE_KEYS` mirror in `test_prop_action_payloads.py`, and the two migration-baseline
assertions in `test_repo_state.py` and `test_prop_migrations_idempotent.py`.

### Running the suite

Per the steering document, and scoped to `tests/` — a bare `pytest -q` walks the vendored product
trees and dies after about nineteen minutes:

```powershell
docker run -d --rm --name vqpg -e POSTGRES_USER=growth -e POSTGRES_PASSWORD=growth `
  -e POSTGRES_DB=vqtest -p 5433:5432 postgres:16
$env:GROWTH_DB_URL='postgresql://growth:growth@127.0.0.1:5433/vqtest'; pytest tests/ -q
```

Use `127.0.0.1` rather than `localhost`, since a separate Windows PostgreSQL may hold 5432. If a run
is interrupted, recreate the database before the next one: `dropdb vqtest && createdb -O growth
vqtest`. Tables are created by the tests, which from this feature onward means `migrate.run()`
applies all ten SQL files — so an interrupted run leaves a half-migrated database and the recreate
step stops being optional.
