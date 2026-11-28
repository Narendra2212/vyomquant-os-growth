"""Property 18: reconciliation reports exactly the measures that differ, and writes nothing else.

Feature: saas-data-integration
Property 18: Reconciliation reports exactly the measures that differ, and writes nothing else
Validates: Requirements 4.5, 5.2, 5.4, 5.5, 5.6, 5.7

Six claims, generated over pairs of (SaaS totals, Growth_OS totals):

1. The divergence rows name *exactly* the measures whose values differ -- none for an equal
   measure, one per differing measure, each carrying the measure, both values and the range.
2. `payments`, `commissions` and `payouts` are byte-identical to their pre-run state.
3. The recorded delivery lag is the ingest timestamp minus the source timestamp, negative values
   under clock skew included rather than clamped or dropped.
4. The dashboard count excludes resolved rows.
5. For any subset of the measures made to fail, each refusal is recorded and the rest still
   produce their rows.
6. Repeating a backfill over the same range leaves the Event_Store row count unchanged.

CLAIM 5 CHANGED THE MODULE. The first version of `reconcile` read all four SaaS counts inside one
`try`, so a single missing view failed all of them and "the remaining measures are still
attempted" was false. Writing this property is what surfaced it. The fix also had to roll the
transaction back after each failed statement -- PostgreSQL leaves an aborted transaction after an
error and answers every later statement with *"current transaction is aborted"*, which would have
turned one missing view into four identical refusals that looked like four separate faults.

CLAIM 2 IS A DIGEST, NOT A ROW COUNT. `md5(string_agg(row::text))` over each table catches a run
that rewrote a value in place, which a count cannot see. The module reads `payments` to compute
its own side of a measure, so "touches nothing" would be false; what must hold is that it writes
nothing there.

Needs a database.
"""
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, migrate, saaslink  # noqa: E402
from growth_api.app.db import DSN, one, q  # noqa: E402

_RUN = secrets.token_hex(4)

#: A window of its own, far from every other file's data, so "exactly the measures that differ"
#: is a statement about this example and not about the table's history.
START = date(2037, 6, 1)
END = date(2037, 6, 8)
WINDOW = saaslink.Range(START, END)

#: Counted per execution so each example's rows are distinguishable in a counterexample.
_seq = {"n": 0}

_STUB = (
    "CREATE SCHEMA IF NOT EXISTS growth_ro",
    """CREATE TABLE IF NOT EXISTS growth_ro.accounts (
         account_id text, email text, created_at timestamptz,
         current_plan text, subscription_state text, last_active_at timestamptz)""",
    """CREATE TABLE IF NOT EXISTS growth_ro.payments (
         payment_id text, account_id text, amount_minor bigint, currency text,
         paid_at timestamptz, refunded_at timestamptz, plan text)""",
    """CREATE TABLE IF NOT EXISTS growth_ro.referral_relationships (
         referrer_account_id text, referred_account_id text, code text,
         created_at timestamptz, status text)""",
    """CREATE TABLE IF NOT EXISTS growth_ro.referral_codes (
         code text, owner_account_id text, created_at timestamptz)""",
)

MONEY_TABLES = ("payments", "commissions", "payouts")


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()
    for statement in _STUB:
        q(statement)


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv(saaslink.DSN_ENV, DSN)
    _reset()
    yield


def _reset():
    for table in ("growth_ro.accounts", "growth_ro.payments",
                  "growth_ro.referral_relationships", "growth_ro.referral_codes"):
        q("DELETE FROM " + table)
    q("DELETE FROM product_events WHERE source = 'backfill'"
      " OR (occurred_at >= %s AND occurred_at < %s)", (START, END))
    q("DELETE FROM attributions WHERE relationship_created_at >= %s"
      " AND relationship_created_at < %s", (START, END))
    q("DELETE FROM payments WHERE paid_at >= %s AND paid_at < %s", (START, END))
    q("DELETE FROM reconciliation_divergences WHERE range_start = %s", (START,))


def _tag(label):
    _seq["n"] += 1
    return label + "-" + _RUN + "-" + str(_seq["n"])


def _ts(day=3, hour=12):
    return datetime(2037, 6, day, hour, tzinfo=timezone.utc)


def _digest(table: str) -> str:
    """A content digest, so an in-place rewrite is visible where a count would not be."""
    return one("SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) AS d"
               " FROM " + table + " t")["d"]


def _snapshot() -> dict[str, str]:
    return {name: _digest(name) for name in MONEY_TABLES}


# ---------------- seeding both sides to generated values ----------------

def _seed_saas_accounts(n):
    for _ in range(n):
        q("""INSERT INTO growth_ro.accounts (account_id, email, created_at)
             VALUES (%s,%s,%s)""", (_tag("sa"), _tag("sa") + "@x.test", _ts()))


def _seed_growth_accounts(n):
    for _ in range(n):
        q("""INSERT INTO product_events (user_email, event, props, source, occurred_at)
             VALUES (%s,'signed_up','{}','webhook',%s)""", (_tag("ga") + "@x.test", _ts()))


def _seed_saas_relationships(n):
    for _ in range(n):
        q("""INSERT INTO growth_ro.referral_relationships
               (referrer_account_id, referred_account_id, code, created_at)
             VALUES (%s,%s,'C',%s)""", (_tag("sr"), _tag("sr2"), _ts(4)))


def _seed_growth_relationships(n):
    for _ in range(n):
        q("""INSERT INTO attributions (user_email, kind, code, status, source,
                                       referrer_account_id, relationship_created_at)
             VALUES (%s,'affiliate','c','valid','relationship','r',%s)""",
          (_tag("gr") + "@x.test", _ts(4)))


def _seed_saas_payments(rows):
    """`rows` is a list of (minor, currency, refunded) triples."""
    for minor, currency, refunded in rows:
        q("""INSERT INTO growth_ro.payments
               (payment_id, account_id, amount_minor, currency, paid_at, refunded_at)
             VALUES (%s,%s,%s,%s,%s,%s)""",
          (_tag("sp"), "acct", minor, currency, _ts(3), _ts(5) if refunded else None))


def _seed_growth_payments(rows):
    for minor, currency, refunded in rows:
        q("""INSERT INTO payments (payment_id, user_email, amount_inr, plan, paid_at,
                                   refunded_at, amount_minor, currency)
             VALUES (%s,%s,%s,'pro',%s,%s,%s,%s)""",
          (_tag("gp"), _tag("gp") + "@x.test", Decimal(minor) / 100, _ts(3),
           _ts(5) if refunded else None, minor, currency))


_COUNTS = st.integers(min_value=0, max_value=3)
_PAYMENT_ROWS = st.lists(
    st.tuples(st.integers(min_value=1, max_value=50000),
              st.sampled_from(["INR", "USD"]),
              st.booleans()),
    min_size=0, max_size=3)


@st.composite
def scenarios(draw):
    return {
        "saas_accounts": draw(_COUNTS),
        "growth_accounts": draw(_COUNTS),
        "saas_relationships": draw(_COUNTS),
        "growth_relationships": draw(_COUNTS),
        "saas_payments": draw(_PAYMENT_ROWS),
        "growth_payments": draw(_PAYMENT_ROWS),
    }


def _expected(case) -> dict[str, tuple[Decimal, Decimal]]:
    """The measures that *should* differ, computed from the generated inputs alone.

    Deliberately not from `saaslink`'s own queries: an expectation derived from the module under
    test would agree with it however wrong both were.
    """
    saas_pay = case["saas_payments"]
    growth_pay = case["growth_payments"]
    expected = {
        "account_count": (case["saas_accounts"], case["growth_accounts"]),
        "relationship_count": (case["saas_relationships"], case["growth_relationships"]),
        "payment_count": (len(saas_pay), len(growth_pay)),
        "refund_count": (sum(1 for r in saas_pay if r[2]),
                         sum(1 for r in growth_pay if r[2])),
    }
    differing = {m: (Decimal(a), Decimal(b)) for m, (a, b) in expected.items() if a != b}

    for currency in {"INR", "USD"}:
        saas_total = sum(r[0] for r in saas_pay if r[1] == currency)
        growth_total = sum(r[0] for r in growth_pay if r[1] == currency)
        if saas_total != growth_total:
            differing["payment_total_" + currency] = (Decimal(saas_total),
                                                      Decimal(growth_total))
    return differing


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(case=scenarios())
def test_exactly_the_differing_measures_are_reported_and_no_money_is_written(case):
    """Claims 1 and 2 together: exactly the differences, and nothing written to the money tables."""
    _reset()
    _seed_saas_accounts(case["saas_accounts"])
    _seed_growth_accounts(case["growth_accounts"])
    _seed_saas_relationships(case["saas_relationships"])
    _seed_growth_relationships(case["growth_relationships"])
    _seed_saas_payments(case["saas_payments"])
    _seed_growth_payments(case["growth_payments"])

    before = _snapshot()
    report = saaslink.reconcile(WINDOW)

    assert report.errors == (), report.errors

    # Claim 1. Comparison divergences only: the lag rows carry no SaaS value and are observations.
    compared = {d.measure: d for d in report.divergences if d.saas_value is not None}
    expected = _expected(case)
    assert set(compared) == set(expected), (sorted(compared), sorted(expected))
    for measure, (saas_value, growth_value) in expected.items():
        row = compared[measure]
        assert (row.saas_value, row.growth_value) == (saas_value, growth_value), measure
        assert (row.range_start, row.range_end) == (START, END)

    # One row per differing measure in the ledger, and none for an equal one.
    stored = q("""SELECT measure, count(*) AS n FROM reconciliation_divergences
                  WHERE range_start = %s AND saas_value IS NOT NULL
                  GROUP BY measure""", (START,))
    assert {r["measure"]: r["n"] for r in stored} == {m: 1 for m in expected}

    # Claim 2. Byte-identical, which a row count could not show.
    assert _snapshot() == before


@settings(max_examples=30, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(offsets=st.lists(st.integers(min_value=-7200, max_value=7200),
                        min_size=1, max_size=5))
def test_the_lag_is_ingest_minus_source_including_negative_values(offsets):
    """Claim 3. A negative lag is clock skew, which is a fact worth seeing, not an error to hide."""
    _reset()
    source = _ts(3, 12)
    for offset in offsets:
        q("""INSERT INTO product_events (user_email, event, props, source,
                                         occurred_at, source_ts)
             VALUES (%s,'last_active','{}','webhook',%s,%s)""",
          (_tag("lag") + "@x.test", source + timedelta(seconds=offset), source))

    report = saaslink.reconcile(WINDOW)

    lag = {d.measure: d.growth_value for d in report.divergences
           if d.measure.startswith("delivery_lag")}
    assert set(lag) == {saaslink.LAG_P50, saaslink.LAG_MAX}
    assert lag[saaslink.LAG_MAX] == Decimal(max(offsets))
    # p50 of an even-sized sample is interpolated by percentile_cont, so bound it rather than
    # restating PostgreSQL's interpolation rule.
    assert Decimal(min(offsets)) <= lag[saaslink.LAG_P50] <= Decimal(max(offsets))
    # No SaaS counterpart: a lag is an observation of our own delivery.
    for divergence in report.divergences:
        if divergence.measure.startswith("delivery_lag"):
            assert divergence.saas_value is None


@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(broken=st.lists(st.sampled_from(sorted(saaslink._SAAS_COUNTS)),
                       min_size=1, max_size=3, unique=True))
def test_a_failing_subset_is_recorded_and_the_rest_still_report(broken):
    """Claim 5, and the claim that changed the module.

    A measure is made to fail by pointing its statement at a view that does not exist. Every
    failure must be recorded and every *other* measure must still produce its row -- which the
    first implementation could not do, because all four counts shared one `try` and one
    transaction.
    """
    _reset()
    _seed_saas_accounts(2)
    _seed_saas_relationships(2)
    _seed_saas_payments([(100, "INR", False)])

    original = dict(saaslink._SAAS_COUNTS)
    try:
        for measure in broken:
            saaslink._SAAS_COUNTS[measure] = (
                "SELECT count(*) AS n FROM growth_ro.does_not_exist"
                " WHERE created_at >= %s AND created_at < %s")
        report = saaslink.reconcile(WINDOW)
    finally:
        saaslink._SAAS_COUNTS.clear()
        saaslink._SAAS_COUNTS.update(original)

    assert len(report.errors) == len(broken), (report.errors, broken)
    for message in report.errors:
        assert saaslink.DSN_ENV in message, message

    # The measures that were not broken were still examined...
    survivors = set(original) - set(broken)
    assert survivors <= set(report.measures_examined), (survivors, report.measures_examined)
    # ...and none of the broken ones were.
    assert set(broken).isdisjoint(report.measures_examined)
    # The totals measure is untouched by any of this and still runs.
    assert "payment_total" in report.measures_examined


@settings(max_examples=20, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(rows=st.lists(st.integers(min_value=1, max_value=99999), min_size=0, max_size=4))
def test_repeating_a_backfill_leaves_the_event_count_unchanged(rows):
    """Claim 6. R5.2 through the conflict clause alone, with no deduplication rule of its own."""
    _reset()
    _seed_saas_payments([(minor, "INR", False) for minor in rows])

    def events_in_range():
        return one("SELECT count(*) AS n FROM product_events WHERE source='backfill'")["n"]

    first = saaslink.backfill(WINDOW)
    after_first = events_in_range()
    assert first.inserted == len(rows)
    assert after_first == len(rows)

    second = saaslink.backfill(WINDOW)

    assert second.examined == len(rows)
    assert second.inserted == 0
    assert events_in_range() == after_first


@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(open_rows=st.integers(min_value=0, max_value=4),
       resolved_rows=st.integers(min_value=0, max_value=4))
def test_the_dashboard_count_excludes_resolved_rows(open_rows, resolved_rows):
    """Claim 4, asserted against `reconciliation_open` -- the view the card reads."""
    _reset()
    for _ in range(open_rows):
        q("""INSERT INTO reconciliation_divergences
               (measure, range_start, range_end, saas_value, growth_value)
             VALUES ('account_count',%s,%s,1,2)""", (START, END))
    for _ in range(resolved_rows):
        q("""INSERT INTO reconciliation_divergences
               (measure, range_start, range_end, saas_value, growth_value, resolved_at)
             VALUES ('payment_count',%s,%s,3,4, now())""", (START, END))

    counted = one("""SELECT count(*) AS n FROM reconciliation_open
                     WHERE range_start = %s""", (START,))["n"]
    total = one("""SELECT count(*) AS n FROM reconciliation_divergences
                   WHERE range_start = %s""", (START,))["n"]

    assert counted == open_rows
    assert total == open_rows + resolved_rows
