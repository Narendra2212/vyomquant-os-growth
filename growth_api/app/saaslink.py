"""Backfill and Reconciler: the read-only path into SaaS_Platform (task 18.1).

Requirements 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.6, 5.7.

**This module reads SaaS_Platform and writes exactly one Growth_OS table.** `SELECT` only against
the remote database, `INSERT` only into `reconciliation_divergences` (and, for backfill, into
`product_events`). It never touches `payments`, `commissions` or `payouts`, and that is stated as
a prohibition rather than left as an observation: the tempting next feature is an auto-fixer that
closes a divergence by rewriting money with no human in the loop. A reconciler that can also
correct is a reconciler nobody can trust, because a disagreement between the two systems is
evidence that one of them is wrong and neither this code nor a cron expression can tell which.

**`readonly()` is separate from `db.conn()` on purpose.** `db.DSN` is the Growth_OS database and
this one is somebody else's. A single helper that could return either would eventually return the
wrong one, and the failure would be a write against production SaaS data. Keeping two functions
means the mistake has to be typed out explicitly.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterator

import psycopg
from fastapi import APIRouter, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg.rows import dict_row

from . import ingest, safe
from .common import require_admin, require_key
from .db import q
from .safe import Reason
from .ui import admin_page, esc

#: The environment variable holding the Readonly_Role DSN (R4.4). Named once so the refusal
#: message and the connection read the same string.
DSN_ENV = "SAAS_READONLY_DSN"

#: The Readonly_View schema and the four views R4.3 defines. These names are a **deployment
#: fact**, not a constant this repository can assert: the views live in the SaaS repository
#: (tasks 17.2 and 17.3) and the design's table describes their columns in prose rather than
#: naming them. They are gathered here so a rename is one edit, and so a test can point them at
#: a stand-in schema without patching SQL strings scattered through the module.
SCHEMA = os.getenv("SAAS_READONLY_SCHEMA", "growth_ro").strip() or "growth_ro"
ACCOUNTS = SCHEMA + ".accounts"
PAYMENTS = SCHEMA + ".payments"
RELATIONSHIPS = SCHEMA + ".referral_relationships"
CODES = SCHEMA + ".referral_codes"

#: The six measures R5.3 names. `payment_total` expands to one measure per currency at run time --
#: `payment_total_INR`, `payment_total_USD` -- because R6.7 forbids summing across currencies, and
#: the delivery lag expands to two observations rather than a comparison (R5.6).
MEASURES: tuple[str, ...] = (
    "account_count", "payment_count", "payment_total", "refund_count",
    "relationship_count", "delivery_lag",
)

#: Lag measure names, recorded with `saas_value` NULL because a lag has no SaaS-side counterpart
#: to differ from -- the shape `007_saas_ingest.sql` describes.
LAG_P50 = "delivery_lag_p50_seconds"
LAG_MAX = "delivery_lag_max_seconds"


class Unavailable(Exception):
    """SaaS_Platform cannot be read, carrying operator-facing text that holds no credential.

    The message comes from `safe.safe_detail`, so it names a reason, a variable to check and at
    most an exception type -- never the DSN, which is a credential in URL form.
    """

    def __init__(self, reason: Reason, *, check_vars=(), exception=None) -> None:
        self.reason = reason
        self.detail = safe.safe_detail(reason, exception=exception,
                                       check_vars=list(check_vars))
        super().__init__(self.detail)


@dataclass(frozen=True, slots=True)
class Range:
    """A bounded window, **end exclusive**.

    Exclusive because the alternative double-counts: two adjacent inclusive ranges share their
    boundary day, so a payment on that day appears in both reconciliation runs and reads as a
    divergence in each. Every query below uses `>= start AND < end` for that reason.
    """

    start: date
    end: date

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("Range end must be after start: " + str(self.start)
                             + " .. " + str(self.end))

    @property
    def bounds(self) -> tuple[datetime, datetime]:
        """The window as explicit UTC instants, which is what every query is given.

        **Not the `date` objects, and the difference is a correctness bug rather than a style
        choice.** PostgreSQL casts a `date` to `timestamptz` using the *session* TimeZone, and
        this module runs two queries against two different databases over one window: the
        Growth_OS connection and the SaaS connection. If their sessions differ -- a managed SaaS
        database on UTC, this host on IST -- then `>= '2033-04-01'` means two different instants
        five and a half hours apart, each side counts a different window, and every measure
        diverges for a reason that has nothing to do with the data. The reconciler would report
        disagreement every single run and nobody could tell the spurious ones from the real ones.

        Pinning both ends as UTC instants makes the window the same window on both sides
        whatever either session is set to.
        """
        return (datetime(self.start.year, self.start.month, self.start.day,
                         tzinfo=timezone.utc),
                datetime(self.end.year, self.end.month, self.end.day, tzinfo=timezone.utc))


@dataclass(frozen=True, slots=True)
class Divergence:
    """One differing measure, carrying the four things R5.4 requires plus its currency."""

    measure: str
    saas_value: Decimal | None
    growth_value: Decimal | None
    range_start: date
    range_end: date
    currency: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "measure": self.measure,
            "saas_value": None if self.saas_value is None else str(self.saas_value),
            "growth_value": None if self.growth_value is None else str(self.growth_value),
            "range_start": self.range_start.isoformat(),
            "range_end": self.range_end.isoformat(),
            "currency": self.currency,
        }


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """The shape `POST /saas/reconcile` answers with.

    **Derived from the consumer, not invented.** The design names this type in a signature block
    and never declares it, so the shape was read off `n8n/workflows/14_saas_reconcile.json`, which
    already parses it: it prefers `divergences` as an array and reads `measure` off each element,
    falling back to a numeric `divergences` or `divergence_count`. Both are therefore provided --
    the array and the count -- so each branch of that defensive parser gets what it expects
    instead of landing on its "reply could not be read" path.
    """

    window: Range
    divergences: tuple[Divergence, ...] = ()
    measures_examined: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def divergence_count(self) -> int:
        return len(self.divergences)

    def as_dict(self) -> dict[str, Any]:
        return {
            "range_start": self.window.start.isoformat(),
            "range_end": self.window.end.isoformat(),
            "divergences": [d.as_dict() for d in self.divergences],
            "divergence_count": self.divergence_count,
            "measures_examined": list(self.measures_examined),
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class BackfillReport:
    """What one bounded historical load did. `inserted` counts rows the conflict clause let
    through, so re-running a window reports zero and leaves Event_Store unchanged (R5.2)."""

    window: Range
    examined: int = 0
    inserted: int = 0
    errors: tuple[str, ...] = field(default=())

    def as_dict(self) -> dict[str, Any]:
        return {
            "range_start": self.window.start.isoformat(),
            "range_end": self.window.end.isoformat(),
            "examined": self.examined,
            "inserted": self.inserted,
            "errors": list(self.errors),
        }


@contextmanager
def readonly() -> Iterator[psycopg.Connection]:
    """SaaS_Platform as Readonly_Role (R4.4, R4.5).

    `read_only = True` is belt-and-braces and both halves are wanted: PostgreSQL refuses a write
    because the role holds no privilege on any table, and the session setting refuses it before it
    leaves the client. The second is what protects against a view that was accidentally granted
    more than `SELECT` in the SaaS repository, which this repository cannot see or test.
    """
    dsn = os.getenv(DSN_ENV, "").strip()
    if not dsn:
        raise Unavailable(Reason.NOT_CONFIGURED, check_vars=[DSN_ENV])
    try:
        connection = psycopg.connect(dsn, row_factory=dict_row)
    except Exception as exc:  # noqa: BLE001 - the DSN itself must never reach the message
        raise Unavailable(Reason.UNREACHABLE, check_vars=[DSN_ENV], exception=exc) from None
    try:
        connection.read_only = True
        yield connection
    finally:
        connection.close()


def _record(divergence: Divergence) -> None:
    """One row per differing measure (R5.4). The only write this module makes to Growth_OS
    outside backfill, and deliberately not an upsert: a run is an observation at a point in
    time, and collapsing two runs' observations would lose the history an admin reads."""
    q("""INSERT INTO reconciliation_divergences
           (measure, range_start, range_end, saas_value, growth_value, currency)
         VALUES (%s,%s,%s,%s,%s,%s)""",
      (divergence.measure, divergence.range_start, divergence.range_end,
       divergence.saas_value, divergence.growth_value, divergence.currency))


def _refusal(exc: BaseException) -> str:
    """Text for a measure that could not be read (R4.5).

    A refused query is recorded and the remaining measures are still attempted: a partial
    comparison still finds divergence, while a run that aborted on the first failure finds none
    and reports a clean reconciliation it never performed.
    """
    if isinstance(exc, Unavailable):
        return exc.detail
    return safe.safe_detail(Reason.CONFIGURATION_ERROR, exception=exc, check_vars=[DSN_ENV])


def _as_decimal(value) -> Decimal:
    return Decimal(0) if value is None else Decimal(str(value))


# ---------------- the Growth_OS side of each measure ----------------
#
# Counted from what Growth_OS actually holds, which is Event_Store for accounts and the
# `payments` and `attributions` tables for the rest. Read-only here too: this module selects
# from them and writes to neither.

def _growth_counts(window: Range) -> dict[str, Decimal]:
    start, end = window.bounds
    accounts = q("""SELECT count(DISTINCT user_email) AS n FROM product_events
                    WHERE event = 'signed_up' AND occurred_at >= %s AND occurred_at < %s""",
                 (start, end))[0]["n"]
    payments = q("""SELECT count(*) AS n FROM payments
                    WHERE paid_at >= %s AND paid_at < %s""", (start, end))[0]["n"]
    refunds = q("""SELECT count(*) AS n FROM payments
                   WHERE refunded_at >= %s AND refunded_at < %s""", (start, end))[0]["n"]
    relationships = q("""SELECT count(*) AS n FROM attributions
                         WHERE source = 'relationship'
                           AND relationship_created_at >= %s
                           AND relationship_created_at < %s""", (start, end))[0]["n"]
    return {
        "account_count": _as_decimal(accounts),
        "payment_count": _as_decimal(payments),
        "refund_count": _as_decimal(refunds),
        "relationship_count": _as_decimal(relationships),
    }


def _growth_totals(window: Range) -> dict[str, Decimal]:
    """Minor-unit totals per currency. Never summed across currencies (R6.7)."""
    rows = q("""SELECT currency, coalesce(sum(amount_minor), 0) AS total FROM payments
                WHERE paid_at >= %s AND paid_at < %s GROUP BY currency""",
             window.bounds)
    return {str(r["currency"]).strip().upper(): _as_decimal(r["total"]) for r in rows}


def _growth_lag(window: Range) -> tuple[Decimal | None, Decimal | None]:
    """p50 and max of `occurred_at - source_ts`, in seconds (R5.6).

    A negative lag is recorded as measured rather than clamped or dropped. It means the two
    clocks disagree, which is a real operational fact an admin should see; clamping it to zero
    would present clock skew as perfect delivery.
    """
    row = q("""SELECT percentile_cont(0.5) WITHIN GROUP (
                   ORDER BY extract(epoch FROM (occurred_at - source_ts))) AS p50,
                 max(extract(epoch FROM (occurred_at - source_ts))) AS worst
               FROM product_events
               WHERE source_ts IS NOT NULL AND occurred_at >= %s AND occurred_at < %s""",
             window.bounds)[0]
    p50 = None if row["p50"] is None else Decimal(str(row["p50"]))
    worst = None if row["worst"] is None else Decimal(str(row["worst"]))
    return p50, worst


# ---------------- reconcile ----------------

#: One SQL statement per SaaS-side count, so each can be attempted -- and fail -- on its own.
#: Held as a mapping rather than inlined in one function because R4.5 requires a refused query to
#: be *recorded* while the remaining measures are still attempted, and a single function reading
#: all four in sequence cannot offer that: the first failure takes the other three with it.
_SAAS_COUNTS: dict[str, str] = {
    "account_count":
        "SELECT count(*) AS n FROM " + ACCOUNTS + " WHERE created_at >= %s AND created_at < %s",
    "payment_count":
        "SELECT count(*) AS n FROM " + PAYMENTS + " WHERE paid_at >= %s AND paid_at < %s",
    "refund_count":
        "SELECT count(*) AS n FROM " + PAYMENTS
        + " WHERE refunded_at >= %s AND refunded_at < %s",
    "relationship_count":
        "SELECT count(*) AS n FROM " + RELATIONSHIPS
        + " WHERE created_at >= %s AND created_at < %s",
}

_SAAS_TOTALS = (
    "SELECT currency, coalesce(sum(amount_minor), 0) AS total FROM " + PAYMENTS
    + " WHERE paid_at >= %s AND paid_at < %s GROUP BY currency")


def _attempt(c: psycopg.Connection, sql: str, window: Range):
    """Run one measure's query, rolling the transaction back if it fails.

    **The rollback is not optional.** A failed statement leaves a PostgreSQL transaction in an
    aborted state, and every later statement on that connection answers *"current transaction is
    aborted, commands ignored until end of transaction block"*. Without this, one missing view
    would turn into four identical refusals and R4.5's "the remaining measures are still
    attempted" would be false in a way that looks like four separate faults.
    """
    try:
        return c.execute(sql, window.bounds).fetchall()
    except Exception:
        c.rollback()
        raise


def reconcile(window: Range) -> ReconcileReport:
    """Compare the six measures over `window` and record one row per difference (R5.3, R5.4).

    Each measure is attempted independently. A measure that cannot be read contributes an error
    string and no divergence, because "could not compare" and "compared equal" are different
    facts and merging them would let an outage read as agreement.
    """
    divergences: list[Divergence] = []
    errors: list[str] = []
    examined: list[str] = []

    growth_counts = _growth_counts(window)
    growth_totals = _growth_totals(window)

    saas_counts: dict[str, Decimal] = {}
    saas_totals: dict[str, Decimal] = {}
    totals_read = False
    try:
        with readonly() as c:
            for measure, sql in _SAAS_COUNTS.items():
                try:
                    saas_counts[measure] = _as_decimal(_attempt(c, sql, window)[0]["n"])
                except Exception as exc:  # noqa: BLE001 - recorded; the rest still run
                    errors.append(_refusal(exc))
            try:
                rows = _attempt(c, _SAAS_TOTALS, window)
                saas_totals = {str(r["currency"]).strip().upper(): _as_decimal(r["total"])
                               for r in rows}
                totals_read = True
            except Exception as exc:  # noqa: BLE001
                errors.append(_refusal(exc))
    except Exception as exc:  # noqa: BLE001 - the connection itself; no SaaS measure is readable
        errors.append(_refusal(exc))

    for measure in _SAAS_COUNTS:
        if measure not in saas_counts:
            continue
        examined.append(measure)
        if saas_counts[measure] != growth_counts[measure]:
            divergences.append(Divergence(measure, saas_counts[measure],
                                          growth_counts[measure], window.start, window.end))

    if totals_read:
        examined.append("payment_total")
        # Every currency either side knows about, so a currency present in one and absent in the
        # other is a divergence against zero rather than a row quietly skipped.
        for currency in sorted(set(saas_totals) | set(growth_totals)):
            saas_value = saas_totals.get(currency, Decimal(0))
            growth_value = growth_totals.get(currency, Decimal(0))
            if saas_value != growth_value:
                divergences.append(Divergence("payment_total_" + currency, saas_value,
                                              growth_value, window.start, window.end,
                                              currency=currency))

    # The lag is an observation of Growth_OS's own delivery, so it is recorded even when the
    # remote side could not be reached (R5.6).
    examined.append("delivery_lag")
    p50, worst = _growth_lag(window)
    for measure, value in ((LAG_P50, p50), (LAG_MAX, worst)):
        if value is not None:
            divergences.append(Divergence(measure, None, value, window.start, window.end))

    for divergence in divergences:
        _record(divergence)

    return ReconcileReport(window=window, divergences=tuple(divergences),
                           measures_examined=tuple(examined), errors=tuple(errors))


# ---------------- backfill ----------------

#: What each view contributes to Event_Store, and the source facts its Event_Id is taken over.
#: `op` is `INSERT` because a backfilled row is the row as it exists now, which is what the
#: trigger would have emitted when it was created.
_BACKFILL = (
    (ACCOUNTS, "accounts", "signed_up", "account_id", "created_at"),
    (PAYMENTS, "payments", "payment_succeeded", "payment_id", "paid_at"),
    (RELATIONSHIPS, "referral_relationships", "referral_linked", "referrer_account_id",
     "created_at"),
)


def backfill(window: Range, *, limit: int = 5000) -> BackfillReport:
    """Load historical rows as Event_Store events, idempotently (R5.1, R5.2).

    The Event_Id is derived with `ingest.derive_event_id` -- the same function the Webhook_Bridge
    trigger's digest mirrors -- so a row the webhook already delivered computes the *same* id
    here. Re-running a window therefore leaves the Event_Store row count unchanged through the
    conflict clause alone, with no deduplication rule of its own.

    `limit` bounds one call. An unbounded historical load is not something a cron expression
    should be able to start, which is why the endpoint is admin-started over a bounded range.
    """
    examined = 0
    inserted = 0
    errors: list[str] = []

    try:
        with readonly() as c:
            for view, table, event_name, pk_column, ts_column in _BACKFILL:
                rows = c.execute(
                    "SELECT * FROM " + view + " WHERE " + ts_column + " >= %s AND "
                    + ts_column + " < %s ORDER BY " + ts_column + " LIMIT %s",
                    (*window.bounds, limit)).fetchall()
                for row in rows:
                    examined += 1
                    if _insert_event(row, table, event_name, pk_column, ts_column):
                        inserted += 1
    except Exception as exc:  # noqa: BLE001 - recorded; a partial load is still progress
        errors.append(_refusal(exc))

    return BackfillReport(window=window, examined=examined, inserted=inserted,
                          errors=tuple(errors))


def digest_timestamp(value) -> str:
    """The canonical text a row-change timestamp contributes to an Event_Id (R3.1, R5.2).

    **This is a contract, and getting it wrong breaks R5.2 silently.** The Event_Id is a digest
    over `(schema, table, pk, op, changed_at)` with `changed_at` as *text*, so the rendering is
    part of the identifier. `str(datetime)` is not a stable rendering: psycopg returns a
    `timestamptz` converted to the session's TimeZone, so the same row read by two connections
    with different `TimeZone` settings produces two different strings and therefore two different
    Event_Ids -- and backfill would insert a duplicate of a row the webhook had already
    delivered, which is exactly what R5.2 promises cannot happen. The first version of this
    module used `str()` and the test caught it, because this host's session timezone is IST while
    the test built its timestamps in UTC.

    Normalising to UTC first makes the text a function of the instant alone. `str()` on a
    UTC-aware datetime yields `2033-04-03 12:00:00+00:00`, which is what the Webhook_Bridge
    trigger must also produce -- `concat_ws` renders a `timestamptz` through the session TimeZone
    too, so task 17.1's trigger needs an explicit `AT TIME ZONE 'UTC'` rather than the default.
    That requirement belongs in the SaaS repository and is noted here because this is the half
    that can be read.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return str(value.astimezone(timezone.utc))
    return str(value)


def _insert_event(row: dict, table: str, event_name: str, pk_column: str,
                  ts_column: str) -> bool:
    """One Event_Store row, or False when the conflict clause recognised it (R5.2)."""
    pk = row.get(pk_column)
    changed_at = row.get(ts_column)
    email = row.get("email") or row.get("user_email")
    if pk is None or changed_at is None:
        return False
    event_id = ingest.derive_event_id(SCHEMA, table, str(pk), "INSERT",
                                      digest_timestamp(changed_at))
    props = {k: _jsonable(v) for k, v in row.items() if k != "email"}
    import json as _json
    written = q("""INSERT INTO product_events
                     (user_email, event, props, event_id, source, source_ts)
                   VALUES (%s,%s,%s,%s,'backfill',%s)
                   ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING
                   RETURNING id""",
                (str(email or "").strip().lower(), event_name, _json.dumps(props),
                 event_id, changed_at))
    return bool(written)


def _jsonable(value):
    """Props go into a jsonb column, so a date or a Decimal becomes text rather than raising."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ---------------- the endpoints and the admin surface (task 18.2) ----------------

router = APIRouter()

#: Deferrals past this many retries are listed for review (R5.5). The same variable the
#: hourly sweep reads, so the page lists exactly what the sweep has given up on.
def _retry_limit() -> int:
    try:
        return max(0, int(os.getenv("COMMISSION_RETRY_LIMIT", "24").strip() or 24))
    except ValueError:
        return 24


def _yesterday() -> Range:
    """The default reconcile window: the last complete UTC day.

    Complete, and that is the point. Reconciling *today* compares a window the SaaS platform is
    still writing into against one Growth_OS is still receiving, so the two sides legitimately
    differ and the run reports divergence that resolves itself an hour later. A scheduled
    reconciler that cries wolf daily is one nobody reads.
    """
    today = datetime.now(timezone.utc).date()
    return Range(today - timedelta(days=1), today)


def _window_from(start: date | None, end: date | None) -> Range:
    if start is None or end is None:
        return _yesterday()
    return Range(start, end)


@router.post("/saas/reconcile", dependencies=[Depends(require_key)])
def reconcile_route(start: date | None = None, end: date | None = None) -> dict[str, Any]:
    """R5.1, R5.4. Machine-driven, so `require_key` and no page.

    Answers with `ReconcileReport.as_dict()`, whose shape is what
    `n8n/workflows/14_saas_reconcile.json` already parses.
    """
    return reconcile(_window_from(start, end)).as_dict()


@router.post("/admin/saas/backfill", dependencies=[Depends(require_admin)])
def backfill_route(start: date = Form(...), end: date = Form(...),
                   limit: int = Form(5000)):
    """R5.1. Admin-started over a bounded range, deliberately not scheduled.

    An unbounded historical load is not something a cron expression should be able to start: it
    reads another system's whole history through a connection shared with live traffic. A human
    picking two dates is the rate limit.
    """
    report = backfill(Range(start, end), limit=max(1, min(int(limit), 50000)))
    return RedirectResponse(
        "/admin/reconciliation?backfilled=" + str(report.inserted)
        + "&examined=" + str(report.examined), status_code=303)


@router.get("/admin/reconciliation", response_class=HTMLResponse,
            dependencies=[Depends(require_admin)])
def reconciliation_page(backfilled: int | None = None, examined: int | None = None):
    """R3.6, R5.4, R5.5: the four things an admin has to be able to see in one place.

    Unresolved divergences, the dead-letter rows with their reasons, the Event_Id mismatches, and
    the deferrals the retry sweep has given up on. Four queries rather than one union: they are
    four different kinds of unresolved thing and a combined list would need a type column to be
    readable anyway.
    """
    divergences = q("""SELECT measure, range_start, range_end, saas_value, growth_value,
                              currency, observed_at
                       FROM reconciliation_open ORDER BY observed_at DESC, measure LIMIT 200""")
    dead = q("""SELECT id, received_at, reason, event_name FROM ingest_dead_letters
                WHERE resolved_at IS NULL ORDER BY received_at DESC LIMIT 100""")
    mismatched = q("""SELECT event_id, event, user_email, occurred_at FROM product_events
                      WHERE id_mismatch ORDER BY occurred_at DESC LIMIT 100""")
    stuck = q("""SELECT payment_id, user_email, reason, attempts, last_error, created_at
                 FROM deferred_commissions
                 WHERE resolved_at IS NULL AND attempts >= %s
                 ORDER BY attempts DESC, created_at LIMIT 100""", (_retry_limit(),))

    def table(head: str, rows: list[str], empty: str) -> str:
        cols = head.count("<th>") or 1
        body = "".join(rows) or ("<tr><td colspan=" + str(cols) + " class=muted>"
                                 + empty + "</td></tr>")
        return "<table><tr>" + head + "</tr>" + body + "</table>"

    def money(value, currency) -> str:
        return "&mdash;" if value is None else esc(str(value)) + (
            " " + esc(currency) if currency else "")

    flash = ""
    if backfilled is not None:
        flash = ("<p class=muted>Backfill examined " + esc(examined) + " rows and inserted "
                 + esc(backfilled) + ". Re-running the same window inserts none.</p>")

    divergence_rows = [
        "<tr><td>" + esc(r["measure"]) + "</td><td>" + esc(r["range_start"]) + " &rarr; "
        + esc(r["range_end"]) + "</td><td>" + money(r["saas_value"], r["currency"])
        + "</td><td>" + money(r["growth_value"], r["currency"]) + "</td><td>"
        + esc(r["observed_at"]) + "</td></tr>" for r in divergences]
    dead_rows = [
        "<tr><td>" + esc(r["received_at"]) + "</td><td><code>" + esc(r["reason"])
        + "</code></td><td>" + esc(r["event_name"] or "&mdash;") + "</td></tr>" for r in dead]
    mismatch_rows = [
        "<tr><td><code>" + esc((r["event_id"] or "")[:16]) + "</code></td><td>"
        + esc(r["event"]) + "</td><td>" + esc(r["user_email"]) + "</td><td>"
        + esc(r["occurred_at"]) + "</td></tr>" for r in mismatched]
    stuck_rows = [
        "<tr><td><code>" + esc(r["payment_id"]) + "</code></td><td>" + esc(r["user_email"])
        + "</td><td>" + esc(r["reason"]) + "</td><td>" + esc(r["attempts"]) + "</td><td>"
        + esc(r["last_error"] or "&mdash;") + "</td></tr>" for r in stuck]

    body = (
        "<div class=card><b>Backfill a range</b>"
        "<p class=muted>Reads SaaS_Platform history and records any event it has not already "
        "seen. Safe to repeat: a row already delivered computes the same Event_Id and is "
        "ignored.</p>"
        "<form method=post action='/admin/saas/backfill'>"
        "<label>From</label> <input type=date name=start required> "
        "<label>To (exclusive)</label> <input type=date name=end required> "
        "<button>Backfill</button></form>" + flash + "</div>"
        + "<div class=card><b>Unresolved divergences</b>"
        + table("<th>Measure</th><th>Range</th><th>SaaS</th><th>Growth OS</th><th>Observed</th>",
                divergence_rows, "No divergences: the two systems agree on every measure.")
        + "</div><div class=card><b>Rejected payloads</b>"
        + table("<th>Received</th><th>Reason</th><th>Event</th>", dead_rows,
                "No rejected payloads.")
        + "</div><div class=card><b>Event id mismatches</b>"
        "<p class=muted>Accepted and recorded, with the digest flagged: the delivery did not "
        "match the id its own source facts imply.</p>"
        + table("<th>Event id</th><th>Event</th><th>Account</th><th>Occurred</th>",
                mismatch_rows, "No mismatches.")
        + "</div><div class=card><b>Deferrals past " + esc(_retry_limit()) + " retries</b>"
        + table("<th>Payment</th><th>Account</th><th>Reason</th><th>Attempts</th>"
                "<th>Last error</th>", stuck_rows, "Nothing stuck.")
        + "</div>")
    return admin_page("Reconciliation", body, active="/admin/reconciliation")
