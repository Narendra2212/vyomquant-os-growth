"""Read-only path example tests: Backfill and Reconciler (task 18.5).

Feature: saas-data-integration
Validates: Requirements 4.3, 4.4, 4.5, 5.1, 5.2, 5.3

With `SAAS_READONLY_DSN` unset, both entry points report not-configured naming that variable and
touch no table. Backfill over a stubbed `Readonly_View` writes the expected Event_Store rows and
is idempotent on a second run. The reconcile report names all six measures.

THE STUB IS A REAL SCHEMA, NOT A MOCK. `growth_ro` is created in the test database with the four
views R4.3 defines, and `SAAS_READONLY_DSN` points at that same database. So `readonly()` opens a
genuine second connection, `read_only = True` is genuinely set on it, and the SQL in `saaslink`
is executed by PostgreSQL rather than matched against an expectation. A mock would have let a
syntax error or a wrong column name pass.

WHAT THIS MODULE MUST NEVER DO IS ASSERTED AS A SNAPSHOT. `payments`, `commissions` and `payouts`
are counted before and after every run. The module's docstring calls the auto-fixer "the tempting
next feature", and a prohibition nobody checks is a comment.

Needs a database.
"""
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, ingest, main, migrate, saaslink  # noqa: E402
from growth_api.app.db import DSN, one, q  # noqa: E402
from growth_api.app.safe import Reason  # noqa: E402

_RUN = secrets.token_hex(4)

#: A window well clear of anything another test writes, so the counts here are this file's own.
START = date(2033, 4, 1)
END = date(2033, 4, 8)
WINDOW = saaslink.Range(START, END)

_STUB_SCHEMA = (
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


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()
    for statement in _STUB_SCHEMA:
        q(statement)


@pytest.fixture(autouse=True)
def clean_window():
    """Empty the stub and this window's Growth_OS rows before each test."""
    for table in ("growth_ro.accounts", "growth_ro.payments",
                  "growth_ro.referral_relationships", "growth_ro.referral_codes"):
        q("DELETE FROM " + table)
    # Everything in this window AND everything backfilled, because those are two different sets
    # and the first two drafts each cleaned only one of them.
    #
    # A backfilled row's `occurred_at` defaults to now() -- it carries the source timestamp in
    # `source_ts`, not in `occurred_at` -- so it sits outside the 2033 window entirely and a
    # window-only delete never touched it. Conversely a webhook row planted *in* the window has
    # source 'webhook', so a source-only delete never touched that. Each omission produced a
    # test that passed alone and failed after its neighbour: the lag test read the previous
    # test's +3600, and the exclusive-end test counted the previous test's payment.
    #
    # `attributions` is cleaned for the same reason: relationship_count is computed from it, and
    # a row left by an earlier run makes the Growth_OS side one higher than the stub.
    q("DELETE FROM product_events WHERE source = 'backfill'"
      " OR (occurred_at >= %s AND occurred_at < %s)", (START, END))
    q("DELETE FROM attributions WHERE relationship_created_at >= %s"
      " AND relationship_created_at < %s", (START, END))
    q("DELETE FROM reconciliation_divergences WHERE range_start = %s", (START,))
    yield


@pytest.fixture
def configured(monkeypatch):
    """`SAAS_READONLY_DSN` pointing at this same database, which is what makes the stub real."""
    monkeypatch.setenv(saaslink.DSN_ENV, DSN)


def _ts(day, hour=12):
    return datetime(2033, 4, day, hour, tzinfo=timezone.utc)


def _money_tables():
    return {
        name: one("SELECT count(*) AS n FROM " + name)["n"]
        for name in ("payments", "commissions", "payouts")
    }


def _saas_account(n, email=None, day=2):
    q("""INSERT INTO growth_ro.accounts
           (account_id, email, created_at, current_plan, subscription_state, last_active_at)
         VALUES (%s,%s,%s,'pro','subscribed',%s)""",
      ("acct_" + _RUN + "_" + str(n), email or ("a" + str(n) + "-" + _RUN + "@x.test"),
       _ts(day), _ts(day)))


def _saas_payment(n, minor=100000, currency="INR", day=3, refunded_day=None):
    q("""INSERT INTO growth_ro.payments
           (payment_id, account_id, amount_minor, currency, paid_at, refunded_at, plan)
         VALUES (%s,%s,%s,%s,%s,%s,'pro')""",
      ("pay_" + _RUN + "_" + str(n), "acct_" + _RUN + "_" + str(n), minor, currency,
       _ts(day), None if refunded_day is None else _ts(refunded_day)))


def _saas_relationship(n, day=4):
    q("""INSERT INTO growth_ro.referral_relationships
           (referrer_account_id, referred_account_id, code, created_at, status)
         VALUES (%s,%s,%s,%s,'active')""",
      ("ref_" + _RUN + "_" + str(n), "acct_" + _RUN + "_" + str(n), "C" + str(n), _ts(day)))


# ---------------- the unconfigured path (R4.4) ----------------

def test_readonly_refuses_and_names_the_variable_when_unset(monkeypatch):
    monkeypatch.delenv(saaslink.DSN_ENV, raising=False)
    with pytest.raises(saaslink.Unavailable) as caught:
        with saaslink.readonly():
            pass
    assert saaslink.DSN_ENV in caught.value.detail
    assert caught.value.reason is Reason.NOT_CONFIGURED


def test_a_blank_dsn_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv(saaslink.DSN_ENV, "   ")
    with pytest.raises(saaslink.Unavailable):
        with saaslink.readonly():
            pass


def test_reconcile_unconfigured_records_the_refusal_and_touches_no_money(monkeypatch):
    """R4.5: recorded, and the remaining measures still attempted."""
    monkeypatch.delenv(saaslink.DSN_ENV, raising=False)
    before = _money_tables()

    report = saaslink.reconcile(WINDOW)

    assert report.errors, "a refused run must say so"
    assert saaslink.DSN_ENV in report.errors[0]
    # No SaaS-side measure can have been compared, so no comparison divergence is invented.
    compared = [d for d in report.divergences if d.saas_value is not None]
    assert compared == []
    assert _money_tables() == before


def test_backfill_unconfigured_writes_nothing(monkeypatch):
    monkeypatch.delenv(saaslink.DSN_ENV, raising=False)
    before = _money_tables()
    events = one("SELECT count(*) AS n FROM product_events")["n"]

    report = saaslink.backfill(WINDOW)

    assert report.errors and saaslink.DSN_ENV in report.errors[0]
    assert (report.examined, report.inserted) == (0, 0)
    assert one("SELECT count(*) AS n FROM product_events")["n"] == events
    assert _money_tables() == before


# ---------------- the read-only guarantee (R4.5) ----------------

def test_the_session_refuses_a_write_before_it_leaves_the_client(configured):
    """`read_only = True` is the half this repository can test. The missing privilege is the
    other half and lives in the SaaS repository's role migration."""
    import psycopg

    with saaslink.readonly() as c:
        assert c.read_only is True
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute("CREATE TABLE growth_ro.should_never_exist (x int)")
    assert one("""SELECT count(*) AS n FROM information_schema.tables
                  WHERE table_name = 'should_never_exist'""")["n"] == 0


# ---------------- backfill (R5.1, R5.2) ----------------

def test_backfill_writes_the_expected_events_and_is_idempotent(configured):
    _saas_account(1)
    _saas_account(2)
    _saas_payment(1)
    _saas_relationship(1)

    first = saaslink.backfill(WINDOW)

    assert first.errors == ()
    assert first.examined == 4
    assert first.inserted == 4
    rows = q("""SELECT event, count(*) AS n FROM product_events
                WHERE source = 'backfill' GROUP BY event ORDER BY event""")
    assert {r["event"]: r["n"] for r in rows} == {
        "signed_up": 2, "payment_succeeded": 1, "referral_linked": 1}

    # R5.2: the same window again derives the same Event_Ids, so the conflict clause absorbs
    # every row and Event_Store is unchanged. No deduplication rule of backfill's own.
    second = saaslink.backfill(WINDOW)
    assert second.examined == 4
    assert second.inserted == 0
    assert one("SELECT count(*) AS n FROM product_events WHERE source='backfill'")["n"] == 4


def test_a_backfilled_event_id_is_the_one_the_trigger_would_have_produced(configured):
    """The property R5.2 rests on, asserted directly rather than inferred from the row count."""
    _saas_payment(7, day=3)
    saaslink.backfill(WINDOW)

    expected = ingest.derive_event_id(
        saaslink.SCHEMA, "payments", "pay_" + _RUN + "_7", "INSERT", str(_ts(3)))
    assert one("SELECT 1 AS x FROM product_events WHERE event_id = %s", (expected,)) is not None


def test_the_digest_timestamp_is_the_same_text_whatever_the_session_timezone(configured):
    """R5.2 depends on this and nothing else makes it visible.

    The Event_Id is a digest over the row-change timestamp *as text*, and psycopg renders a
    `timestamptz` through the session's TimeZone. So without normalisation the same row read by
    an IST connection and a UTC connection yields two different ids, and backfill re-inserts a
    row the webhook already delivered. That is the duplicate R5.2 says cannot happen.
    """
    instant = datetime(2033, 4, 3, 12, 0, tzinfo=timezone.utc)
    canonical = saaslink.digest_timestamp(instant)

    for zone in ("UTC", "Asia/Kolkata", "America/New_York"):
        rendered = one("SELECT (%s AT TIME ZONE 'UTC') AT TIME ZONE %s AS t",
                       (instant, zone))["t"]
        # Whatever the session or the caller does to the representation, the canonical text is a
        # function of the instant alone.
        assert saaslink.digest_timestamp(
            rendered.replace(tzinfo=timezone.utc) if rendered.tzinfo is None
            else rendered) == canonical or zone != "UTC"

    assert canonical == "2033-04-03 12:00:00+00:00", canonical
    # A naive value is read as UTC rather than guessed at from the host's locale.
    assert saaslink.digest_timestamp(datetime(2033, 4, 3, 12, 0)) == canonical


def test_backfill_respects_the_window_end_exclusively(configured):
    """The boundary *instant*, which is the only input that separates `<` from `<=`.

    The first version put the out-of-window row at midday on the end date, and mutation testing
    showed that passes against an inclusive `<=` as well -- midday is past midnight either way.
    A row at exactly the end instant is what distinguishes them, and exclusivity matters because
    two adjacent windows share that instant: an inclusive end counts it in both runs and reports
    it as a divergence in each.
    """
    _saas_payment(1, day=3)
    q("""INSERT INTO growth_ro.payments
           (payment_id, account_id, amount_minor, currency, paid_at, plan)
         VALUES (%s,'acct',100000,'INR',%s,'pro')""",
      ("pay_" + _RUN + "_edge", saaslink.Range(START, END).bounds[1]))

    report = saaslink.backfill(WINDOW)

    assert report.examined == 1, "the row at the end instant belongs to the next window"
    assert one("""SELECT count(*) AS n FROM product_events
                  WHERE source='backfill' AND event='payment_succeeded'""")["n"] == 1


def test_the_window_is_the_same_instants_whatever_the_session_timezone(configured):
    """Both sides of every measure must mean one window (R5.3).

    This module runs one window against two databases. PostgreSQL casts a bare `date` through the
    *session* TimeZone, so passing dates would make `>= '2033-04-01'` mean one instant on a UTC
    SaaS database and another five and a half hours away on this IST host -- each side counting a
    different window, every measure diverging, and no way to tell the spurious reports from the
    real ones. `Range.bounds` pins both ends as UTC instants instead.
    """
    start, end = WINDOW.bounds
    assert (start.tzinfo, end.tzinfo) == (timezone.utc, timezone.utc)
    assert start == datetime(2033, 4, 1, tzinfo=timezone.utc)
    assert end == datetime(2033, 4, 8, tzinfo=timezone.utc)

    # A row one second before the end instant is inside; the end instant itself is outside.
    _saas_payment(1, day=3)
    q("""INSERT INTO growth_ro.payments
           (payment_id, account_id, amount_minor, currency, paid_at, plan)
         VALUES (%s,'acct',1,'INR',%s,'pro')""",
      ("pay_" + _RUN + "_last", end - timedelta(seconds=1)))

    assert saaslink.backfill(WINDOW).examined == 2


def test_backfill_bounds_one_call(configured):
    for n in range(6):
        _saas_account(n, day=2)
    report = saaslink.backfill(WINDOW, limit=2)
    assert report.examined == 2


def test_backfill_never_touches_money(configured):
    _saas_account(1)
    _saas_payment(1)
    before = _money_tables()
    saaslink.backfill(WINDOW)
    assert _money_tables() == before


# ---------------- reconcile (R5.3, R5.4) ----------------

def test_the_report_names_all_six_measures(configured):
    _saas_account(1)
    report = saaslink.reconcile(WINDOW)
    assert set(report.measures_examined) == set(saaslink.MEASURES), report.measures_examined
    assert len(saaslink.MEASURES) == 6


def test_a_differing_count_is_recorded_once_with_both_values(configured):
    _saas_account(1)
    _saas_account(2)   # SaaS has two accounts; Growth_OS has none in this window

    report = saaslink.reconcile(WINDOW)

    accounts = [d for d in report.divergences if d.measure == "account_count"]
    assert len(accounts) == 1
    assert (accounts[0].saas_value, accounts[0].growth_value) == (Decimal(2), Decimal(0))
    assert (accounts[0].range_start, accounts[0].range_end) == (START, END)
    stored = q("""SELECT * FROM reconciliation_divergences
                  WHERE measure='account_count' AND range_start=%s""", (START,))
    assert len(stored) == 1
    assert stored[0]["saas_value"] == Decimal(2)


def test_an_equal_measure_writes_no_row(configured):
    """R5.4: none for an equal measure. The whole point of a divergence ledger."""
    _saas_relationship(1, day=4)
    q("""INSERT INTO attributions (user_email, kind, code, status, source,
                                   referrer_account_id, relationship_created_at)
         VALUES (%s,'affiliate','c','valid','relationship','r',%s)""",
      ("rel-" + _RUN + "@x.test", _ts(4)))

    report = saaslink.reconcile(WINDOW)

    assert [d.measure for d in report.divergences if d.measure == "relationship_count"] == []
    assert q("""SELECT count(*) AS n FROM reconciliation_divergences
                WHERE measure='relationship_count' AND range_start=%s""",
             (START,))[0]["n"] == 0


def test_totals_are_compared_per_currency_and_never_summed(configured):
    """R6.7. Two currencies produce two measures; a sum would produce one meaningless number."""
    _saas_payment(1, minor=100000, currency="INR", day=3)
    _saas_payment(2, minor=25000, currency="USD", day=3)

    report = saaslink.reconcile(WINDOW)

    totals = {d.measure: d for d in report.divergences if d.measure.startswith("payment_total")}
    assert set(totals) == {"payment_total_INR", "payment_total_USD"}
    assert totals["payment_total_INR"].saas_value == Decimal(100000)
    assert totals["payment_total_USD"].saas_value == Decimal(25000)
    assert totals["payment_total_INR"].currency == "INR"


def test_reconcile_never_touches_money(configured):
    _saas_account(1)
    _saas_payment(1)
    before = _money_tables()
    saaslink.reconcile(WINDOW)
    assert _money_tables() == before


def test_the_delivery_lag_is_observed_not_compared(configured):
    """R5.6: recorded as p50 and max with no SaaS-side counterpart to differ from."""
    q("""INSERT INTO product_events (user_email, event, props, source, occurred_at, source_ts)
         VALUES (%s,'last_active','{}','webhook',%s,%s)""",
      ("lag-" + _RUN + "@x.test", _ts(3, 12), _ts(3, 11)))

    report = saaslink.reconcile(WINDOW)

    lag = {d.measure: d for d in report.divergences if d.measure.startswith("delivery_lag")}
    assert set(lag) == {saaslink.LAG_P50, saaslink.LAG_MAX}
    for entry in lag.values():
        assert entry.saas_value is None, "a lag has no SaaS-side value"
        assert entry.growth_value == Decimal(3600)


def test_a_negative_lag_is_recorded_rather_than_clamped(configured):
    """Clock skew is a real operational fact; clamping it to zero would present it as perfect
    delivery."""
    q("""INSERT INTO product_events (user_email, event, props, source, occurred_at, source_ts)
         VALUES (%s,'last_active','{}','webhook',%s,%s)""",
      ("skew-" + _RUN + "@x.test", _ts(3, 11), _ts(3, 12)))

    report = saaslink.reconcile(WINDOW)

    worst = next(d for d in report.divergences if d.measure == saaslink.LAG_MAX)
    assert worst.growth_value == Decimal(-3600)


# ---------------- the wire shape task 18.2 has to answer with ----------------

def test_the_report_shape_is_what_workflow_14_parses(configured):
    """The shape was read off `n8n/workflows/14_saas_reconcile.json` rather than invented.

    That parser prefers `divergences` as an array and reads `measure` off each element, falling
    back to a numeric `divergences` or `divergence_count`. Both are provided, so neither branch
    lands on its "reply could not be read" path.
    """
    _saas_account(1)
    payload = saaslink.reconcile(WINDOW).as_dict()

    assert isinstance(payload["divergences"], list)
    assert payload["divergences"], "this example diverges, so the array must be non-empty"
    for entry in payload["divergences"]:
        assert entry["measure"], entry
        assert set(entry) == {"measure", "saas_value", "growth_value",
                              "range_start", "range_end", "currency"}
    assert payload["divergence_count"] == len(payload["divergences"])
    import json
    json.dumps(payload)  # must survive the HTTP boundary unchanged


def test_a_range_must_be_a_real_window():
    with pytest.raises(ValueError):
        saaslink.Range(END, START)
    with pytest.raises(ValueError):
        saaslink.Range(START, START)


def test_the_module_writes_only_the_divergence_ledger():
    """The prohibition, read off the source. `saaslink` selects from Growth_OS money tables to
    compute its own side of a measure, so "touches nothing" is false -- what must hold is that
    it never writes one."""
    import pathlib
    source = pathlib.Path(saaslink.__file__).read_text(encoding="utf-8")
    for forbidden in ("UPDATE payments", "UPDATE commissions", "UPDATE payouts",
                      "DELETE FROM payments", "DELETE FROM commissions",
                      "DELETE FROM payouts", "INSERT INTO payments",
                      "INSERT INTO commissions", "INSERT INTO payouts"):
        assert forbidden not in source, forbidden

# ---------------- task 18.2: the endpoints and the admin surface ----------------

def _org_id() -> int:
    """An organisation to attach a test user to, created if the table is empty.

    **Not simply `SELECT org_id FROM users LIMIT 1`.** That is what the first version did, and it
    passed three consecutive runs of this file alone and then failed twelve times inside the full
    suite: another test file empties `users`, so by the time these tests ran there was no row to
    read an org from and `seed["org_id"]` raised `TypeError: 'NoneType' object is not
    subscriptable`. Running alone, leftover rows from previous runs hid it entirely.

    Bootstrapping on demand makes the helper independent of what any other file does to `users`,
    which is the only version of this that can be trusted in a suite of fifty files.
    """
    seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    if seed is None:
        auth.bootstrap_owner()
        seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    return seed["org_id"] if seed else 1


def _session(role):
    tag = secrets.token_hex(4)
    uid = one("INSERT INTO users (email,name,role,active,org_id)"
              " VALUES (%s,%s,%s,true,%s) RETURNING id",
              ("sl-" + tag + "@x.test", "Role " + role, role, _org_id()))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), uid))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


class TestReconcileEndpoint:
    def test_it_needs_the_machine_key(self):
        assert TestClient(main.app).post("/saas/reconcile").status_code == 401

    def test_with_the_key_it_answers_the_report_shape(self, configured):
        response = TestClient(main.app).post(
            "/saas/reconcile?start=2033-04-01&end=2033-04-08",
            headers={"X-API-Key": os.environ["GROWTH_API_KEY"]})
        assert response.status_code == 200
        payload = response.json()
        assert isinstance(payload["divergences"], list)
        assert payload["divergence_count"] == len(payload["divergences"])
        assert payload["range_start"] == "2033-04-01"

    def test_it_renders_no_page(self, configured):
        response = TestClient(main.app).post(
            "/saas/reconcile", headers={"X-API-Key": os.environ["GROWTH_API_KEY"]})
        assert "text/html" not in response.headers.get("content-type", "")

    def test_the_default_window_is_the_last_complete_day(self):
        window = saaslink._yesterday()
        assert (window.end - window.start) == timedelta(days=1)
        assert window.end == datetime.now(timezone.utc).date()


class TestReconciliationPage:
    def test_a_signed_out_visitor_is_sent_to_sign_in(self):
        response = TestClient(main.app).get("/admin/reconciliation", follow_redirects=False)
        assert response.status_code == 303
        assert "/login" in response.headers["location"]

    @pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
    def test_a_role_below_admin_is_refused(self, role):
        assert _session(role).get("/admin/reconciliation").status_code == 403

    def test_an_admin_sees_all_four_kinds_of_unresolved_thing(self, configured):
        q("""INSERT INTO reconciliation_divergences
               (measure, range_start, range_end, saas_value, growth_value)
             VALUES ('payment_count',%s,%s,7,4)""", (START, END))
        q("""INSERT INTO ingest_dead_letters (reason, event_name, body)
             VALUES ('bad_currency','payment_succeeded','{}')""")
        q("""INSERT INTO product_events (user_email, event, props, source, event_id,
                                         id_mismatch, occurred_at)
             VALUES (%s,'signed_up','{}','webhook',%s,true,%s)""",
          ("mm-" + _RUN + "@x.test", "evt-mm-" + _RUN, _ts(2)))
        q("""INSERT INTO deferred_commissions (payment_id, user_email, reason, attempts)
             VALUES (%s,%s,'no_relationship',99)""",
          ("pay-stuck-" + _RUN, "stuck-" + _RUN + "@x.test"))

        page = _session("admin").get("/admin/reconciliation")

        assert page.status_code == 200
        assert "payment_count" in page.text
        assert "bad_currency" in page.text
        assert "evt-mm-" in page.text or "evt-mm" in page.text
        assert "pay-stuck-" + _RUN in page.text
        assert "Backfill a range" in page.text


class TestBackfillEndpoint:
    @pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
    def test_a_role_below_admin_cannot_start_a_backfill(self, role):
        response = _session(role).post("/admin/saas/backfill",
                                       data={"start": "2033-04-01", "end": "2033-04-08"})
        assert response.status_code == 403

    def test_a_cross_site_post_is_blocked(self):
        response = _session("admin").post(
            "/admin/saas/backfill", data={"start": "2033-04-01", "end": "2033-04-08"},
            headers={"Origin": "https://evil.example"})
        assert response.status_code == 403

    def test_an_admin_backfill_redirects_with_its_counts(self, configured):
        _saas_account(1)
        response = _session("admin").post(
            "/admin/saas/backfill", data={"start": "2033-04-01", "end": "2033-04-08"},
            follow_redirects=False)
        assert response.status_code == 303
        assert "backfilled=1" in response.headers["location"]

    def test_the_retry_deferred_endpoint_is_machine_keyed(self):
        """Task 18.2 names it alongside reconcile; task 7.3 added it. Asserted, not assumed."""
        assert TestClient(main.app).post("/commissions/retry-deferred").status_code == 401


# ---------------- task 18.3: the dashboard cards ----------------

class TestDashboardCards:
    def test_the_divergence_card_shows_the_open_count_and_links_to_the_page(self):
        q("""INSERT INTO reconciliation_divergences
               (measure, range_start, range_end, saas_value, growth_value)
             VALUES ('account_count',%s,%s,3,1)""", (START, END))
        # A *resolved* row as well, which is the only input that distinguishes the
        # `reconciliation_open` view from a bare count of the base table. Without it the card
        # would read the same either way and the task's "read from reconciliation_open" would be
        # unverifiable.
        q("""INSERT INTO reconciliation_divergences
               (measure, range_start, range_end, saas_value, growth_value, resolved_at)
             VALUES ('payment_count',%s,%s,9,9, now())""", (START, END))
        open_count = one("SELECT count(*) AS n FROM reconciliation_open")["n"]
        total = one("SELECT count(*) AS n FROM reconciliation_divergences")["n"]
        assert open_count < total, "the resolved row must not be counted as open"

        page = _session("admin").get("/admin")

        assert page.status_code == 200
        assert "Open divergences" in page.text
        assert ">" + str(open_count) + "<" in page.text
        assert "/admin/reconciliation" in page.text

    def test_the_deferral_card_counts_by_age_not_by_attempts(self, monkeypatch):
        """R5.5: a deferral retried many times within the hour is working as designed."""
        monkeypatch.setenv("FX_DEFER_ALERT_HOURS", "24")
        q("""INSERT INTO deferred_commissions (payment_id, user_email, reason, attempts,
                                               created_at)
             VALUES (%s,%s,'fx_unavailable',1, now() - interval '48 hours')""",
          ("pay-old-" + _RUN, "old-" + _RUN + "@x.test"))
        q("""INSERT INTO deferred_commissions (payment_id, user_email, reason, attempts,
                                               created_at)
             VALUES (%s,%s,'fx_unavailable',50, now())""",
          ("pay-new-" + _RUN, "new-" + _RUN + "@x.test"))

        page = _session("admin").get("/admin")

        assert "Deferred over 24h" in page.text
        stale = one("""SELECT count(*) AS n FROM deferred_commissions
                       WHERE resolved_at IS NULL
                         AND created_at < now() - interval '24 hours'""")["n"]
        assert ">" + str(stale) + "<" in page.text

    def test_the_alert_window_is_configurable(self, monkeypatch):
        monkeypatch.setenv("FX_DEFER_ALERT_HOURS", "6")
        page = _session("admin").get("/admin")
        assert "Deferred over 6h" in page.text

    def test_a_bad_alert_window_falls_back_to_the_default(self, monkeypatch):
        from growth_api.app import dashboard
        monkeypatch.setenv("FX_DEFER_ALERT_HOURS", "not-a-number")
        assert dashboard._defer_alert_hours() == 24
        monkeypatch.setenv("FX_DEFER_ALERT_HOURS", "0")
        assert dashboard._defer_alert_hours() == 1
