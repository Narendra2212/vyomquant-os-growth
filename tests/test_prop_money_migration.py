"""Property 10: the money migration is idempotent and conserves every total.

Feature: saas-data-integration
Property 10: For any pre-migration set of `payments`, `commissions` and `payouts` rows, and for any
number of applications n >= 1, every minor-unit value equals the value produced by the first
application, every migrated row carries currency INR, `inr_to_minor` agrees with Python's
ROUND_HALF_UP on every tie including negative ties, the sum of each minor-unit column equals the
pre-migration sum of its major-unit column multiplied by one hundred, and the `affiliate_stats`
pending, payable and paid-out totals equal those sums computed independently from the minor-unit
columns.
Validates: Requirements 7.2, 7.3, 7.4, 7.6, 7.7, 22.6

### Why this property is the standing guard on application startup

`migrate.py` is

    for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())

run unconditionally on every application startup, over *every* file from `001` onward. So a
statement in `005`-`010` that is not a no-op on its second application does not fail once: it fails
on every boot from then on, and it cannot be repaired through an application that will not start.
That failure mode is also quiet on the way in -- the boot that breaks the next boot succeeds.

`tests/test_prop_migrations_idempotent.py` covers the file-level half of this (R7.1, R22.9): a new
file declares `IF NOT EXISTS` or `CREATE OR REPLACE`. That runs without a database and catches the
common mistake, and its own docstring calls it weaker than applying the file twice. This module is
the other half -- the applied, value-level half, against PostgreSQL -- and it does not repeat the
declaration scan.

### Why the shipped SQL, never a Python re-implementation

The subject is the eight `*_minor` columns' backfill in `005_money_multicurrency.sql`, the
`inr_to_minor` function beside it, and the four views `010_views.sql` rebuilds. Every assertion
below runs `migrate.run()` and then reads the database. A Python copy of `round(v * 100)` asserted
against itself would pass while the shipped file was broken, which is the one outcome that matters
here, so there is no re-implementation anywhere in this file. For the same reason the tie behaviour
is asserted through `SELECT inr_to_minor(%s)`: the claim `005` makes in its own comments is that
PostgreSQL's `round(numeric)` and Python's `decimal.ROUND_HALF_UP` agree, and only the database can
answer for the first of those.

### Ties, and why both signs

`ROUND_HALF_UP` in `decimal` means away from zero rather than towards positive infinity, and
PostgreSQL's `round(numeric)` is also away from zero. The two therefore agree at `-0.005` -> `-1`
as well as at `0.005` -> `1`. Nothing structural enforces that agreement -- it is two independent
implementation choices in two languages -- so it is generated over at both signs, and
`test_rounding_holds_at_and_around_every_documented_tie` pins the named cases beside the property.

No tie can arise from the backfill itself: its source is a `NUMERIC(12,2)` column, so `v * 100` is
already an integer and `round()` discards nothing. That is what makes R7.7 exact rather than
approximate, and it is also why the tie question has to be asked of `inr_to_minor` directly -- the
function is callable with any scale, and the next caller may not be a two-decimal column.

Measured, not assumed, because it decides whether the tie tests are worth their runtime: rewriting
`inr_to_minor` as `round((v * 100)::float8)::bigint`, which switches PostgreSQL to half to even,
leaves `test_the_money_migration_is_idempotent_and_conserves_every_total` **passing** and fails only
the two tie tests -- six of the fourteen pinned cases among them, since `0.015` rounds to 2 under
either mode. Every row-level and total-level assertion in this file is blind to the rounding mode,
exactly because the column the backfill reads cannot produce a tie. So the direct interrogation of
the function is not a convenience here; it is the only assertion that sees this defect at all.

### The four views, and the one that cannot be widened

`010` rebuilds `affiliate_stats`, `affiliate_stats_minor`, `creator_commission_rows` and
`reconciliation_open`, and the shape fingerprint below covers every view in the schema, including
`funnel_last_30d` from `001`. `affiliate_stats` is the one with a trap in it:
`002_affiliates_referrals_launch.sql` ends with a `CREATE OR REPLACE VIEW affiliate_stats` of
exactly eleven columns and re-executes before `010` on every boot, and PostgreSQL refuses to replace
a view with one holding fewer columns (`cannot drop columns from view`). A widened `affiliate_stats`
would therefore apply cleanly on the boot that widened it and make `002` raise on the next one, for
ever. `test_affiliate_stats_keeps_the_eleven_columns_002_defines` is that guard stated directly, and
the `*_minor` siblings live on `affiliate_stats_minor`, which `002` has never heard of.

Measured too: a twelfth column on `affiliate_stats` applies cleanly, and the next `migrate.run()`
raises `InvalidTableDefinition: cannot drop columns from view` out of `002` -- the file numbered two
boots earlier than the one that was edited. The run that raises rolls back, so the widened view the
first run committed stays, and no further `migrate.run()` can remove it: the repair is to drop the
view by hand and migrate again. That is what "cannot be repaired through the application" means
here, and it is why both the empty-schema case and the populated case apply the migration more than
once rather than trusting the declaration scan.

### Reading the database rather than remembering what was seeded

The expected `affiliate_stats` totals are computed in Python from the generated ledger through
`money.from_major`, not from a second SQL query over the same columns. A query shaped like the
view's own subqueries would restate the view and pass by construction; the ledger is the one
independent account of what the totals must be.

Amounts are drawn through `tests/money_strategies.py`, narrowed to what the legacy rupee column can
hold. No currency is drawn: every row this migration touches is INR by construction, because INR is
the only currency a `NUMERIC(12,2)` rupee column can state, and R7.2 is the assertion that the
migration says so on every row rather than an input to vary.

### Example counts

Deliberately modest where a database is involved and generous where none is. The main property runs
30 examples and each one applies the whole of `app/sql/` between two and four times, which is the
entire cost of the module -- about ninety seconds for the file. The empty-schema case runs 5, since
its only input is n. The tie property runs 200 and the generator-health check 300, because neither
applies a migration: one is a single round trip per example and the other touches no database at
all.
"""
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import migrate, money
from growth_api.app.db import conn

from money_strategies import minors

# ---------------------------------------------------------------------------------------------
# What the migration is accountable for
# ---------------------------------------------------------------------------------------------

#: The eight `*_minor` columns `005` adds, each paired with the legacy rupee column it is filled
#: from. Enumerated as pairs rather than discovered from the catalogue, because the pairing is the
#: claim: R7.7 is a statement about which rupee total each minor-unit total has to equal, and a
#: column discovered at runtime would have no total to be compared against.
#: Two commission columns are filled from the same rupee column -- `src_amount_minor` mirrors
#: `amount_minor` while the source and settlement currencies match, which they do for every
#: migrated row.
MINOR_COLUMNS = (
    ("payments", "amount_minor", "amount_inr"),
    ("commissions", "amount_minor", "amount_inr"),
    ("commissions", "base_minor", "base_inr"),
    ("commissions", "src_amount_minor", "amount_inr"),
    ("commissions", "src_base_minor", "base_inr"),
    ("payouts", "gross_minor", "gross_inr"),
    ("payouts", "tds_minor", "tds_inr"),
    ("payouts", "net_minor", "net_inr"),
)

#: The currency columns R7.2 is about: every migrated row has to read INR on all four.
CURRENCY_COLUMNS = (
    ("payments", "currency"),
    ("commissions", "amount_currency"),
    ("commissions", "src_currency"),
    ("payouts", "currency"),
)

#: The four views `010_views.sql` builds. `funnel_last_30d` from `001` is in the fingerprint too,
#: but these are the ones this feature is answerable for.
VIEWS = (
    "affiliate_stats",
    "affiliate_stats_minor",
    "creator_commission_rows",
    "reconciliation_open",
)

#: `affiliate_stats` as `002` defines it, in `002`'s order. Not a preference: `002` re-executes
#: before `010` on every boot and PostgreSQL cannot replace a view with a narrower one, so a
#: twelfth column here is a permanent startup failure on the boot *after* the one that adds it.
AFFILIATE_STATS_COLUMNS = (
    "id", "name", "code", "status",
    "clicks", "signups", "paid_users", "active_paid_users",
    "pending_inr", "payable_inr", "paid_out_inr",
)

#: Truncated between examples. `affiliates` drags `attributions`, `link_registry`,
#: `creator_tokens` and `classification_history` with it through CASCADE, which is the same reach
#: `test_growth.py`'s `clean_db` has and is cleaned up again in the fixture teardown.
SEEDED_TABLES = "affiliates, payments, commissions, payouts"

#: `commissions.status`, the five values `002`'s CHECK admits. All five are migrated identically --
#: the backfill has no status predicate -- but `affiliate_stats` partitions on them, so the
#: generated set has to reach every bucket: `pending` feeds `pending_inr`, `payable` and
#: `adjustment` feed `payable_inr`, and `paid` and `clawed_back` feed neither.
COMMISSION_STATUSES = ("pending", "payable", "paid", "clawed_back", "adjustment")

#: `006`'s vocabulary. An `adjustment` row must carry one of these and a non-adjustment row must
#: carry none, which `commissions_adjustment_reason_check` enforces in both directions.
ADJUSTMENT_REASONS = ("refund_clawback", "rate_correction")

PAYOUT_STATUSES = ("to_pay", "paid", "held")

# ---------------------------------------------------------------------------------------------
# Generators
# ---------------------------------------------------------------------------------------------

#: The paise counts a `NUMERIC(12,2)` rupee column can state: twelve digits, two after the point,
#: so +/- 9,999,999,999.99.
COLUMN_MAX_MINOR = 10 ** 12 - 1


def paise():
    """`money_strategies.minors()`, narrowed to what the legacy rupee column can hold.

    The shared strategy spans the signed 64-bit range because that is the range of the `bigint`
    `*_minor` columns it was written for. The *input* to this migration is the other column -- the
    `NUMERIC(12,2)` rupee value the backfill reads -- which tops out four orders of magnitude
    lower. A draw outside that is not a hard case, it is a row no database could hold, so it is
    filtered rather than clamped: clamping would pile those draws onto the bound and quietly shrink
    the space to it. The magnitude bands the shared strategy exists for, and the boundary values
    zero and +/- one paise, all survive the narrowing.

    The two column bounds are added back explicitly, because the filter is what takes them away.
    `BOUNDARY_MINORS` carries the signed 64-bit bounds and those are the bounds of the destination
    column, not of this source; the matching boundary for a `NUMERIC(12,2)` is
    +/- 9,999,999,999.99, where `v * 100` is a fourteen-digit value and the `::bigint` cast in
    `inr_to_minor` is the step that could lose it. Left to the filter they would be drawn about
    never: the band they live in is the full 64-bit one, which the filter rejects almost always.
    """
    return st.one_of(
        st.sampled_from((COLUMN_MAX_MINOR, -COLUMN_MAX_MINOR)),
        minors().filter(lambda m: abs(m) <= COLUMN_MAX_MINOR),
    )


def rupees(signed=True):
    """A major-unit rupee value, as the `NUMERIC(12,2)` column would hold it.

    `signed=False` for `payments.amount_inr` and the three `payouts` columns, which no code path
    and no business event can make negative. `commissions.amount_inr` is signed, and `002` says why
    in a comment on the column: "negative for a clawback adjustment". The full signed space of
    `inr_to_minor` is reached by `test_inr_to_minor_rounds_every_tie_away_from_zero` instead, which
    can ask the function directly without inventing a row the schema would not produce.
    """
    counts = paise() if signed else paise().map(abs)
    return counts.map(lambda m: money.to_major(money.Money(m, "INR")))


#: `commissions.rate_pct` is `NUMERIC(5,2)` and is carried unchanged by this migration -- it is a
#: rate, not an amount, and has no minor-unit sibling. Generated anyway because it is NOT NULL.
RATES = st.decimals(
    min_value=Decimal(0), max_value=Decimal(100), places=2,
    allow_nan=False, allow_infinity=False,
)


@st.composite
def commission_rows(draw):
    """One commission and the payment it was earned on.

    One commission per payment, which is what keeps the generated set insertable:
    `uq_commissions_live_payment` admits one row per `payment_id` across `pending`, `payable` and
    `paid`, and `uq_commissions_adjustment` one per `(payment_id, adjustment_reason)`. Generating
    several commissions against one payment would spend most draws being rejected by an index whose
    correctness is Property 6's and Property 12's business, not this one's.
    """
    status = draw(st.sampled_from(COMMISSION_STATUSES))
    return {
        "payment": draw(rupees(signed=False)),
        "base": draw(rupees()),
        "amount": draw(rupees()),
        "rate_pct": draw(RATES),
        "status": status,
        "reason": draw(st.sampled_from(ADJUSTMENT_REASONS)) if status == "adjustment" else None,
    }


@st.composite
def payout_rows(draw):
    """One payout, with `net = gross - tds` rather than three independent draws.

    Nothing in the schema ties the three columns together, so independent draws would be legal --
    and would be three rows' worth of arithmetic that the payout engine cannot produce. The
    migration treats each column separately regardless, so coherence costs this property nothing
    and keeps the generated database one the application could have written.
    """
    gross = draw(paise().map(abs))
    tds = draw(st.integers(min_value=0, max_value=gross))
    return {
        "gross": money.to_major(money.Money(gross, "INR")),
        "tds": money.to_major(money.Money(tds, "INR")),
        "net": money.to_major(money.Money(gross - tds, "INR")),
        "status": draw(st.sampled_from(PAYOUT_STATUSES)),
    }


@st.composite
def ledgers(draw):
    """A pre-migration database: creators, each holding commissions, payments and payouts.

    `extra` holds payments carrying no commission, which is most of a real `payments` table and the
    only way `payments.amount_minor` is exercised on a row the commission backfill never looks at.

    Small by design -- at most three creators, three commissions and two payouts each. The property
    is quantified over row *values*, not over table size: every row goes through the same guarded
    `UPDATE`, so a fourth creator adds a round trip and no new behaviour, and each example pays for
    up to four full `migrate.run()` calls over ten SQL files.
    """
    return [
        {
            "commissions": draw(st.lists(commission_rows(), max_size=3)),
            "payouts": draw(st.lists(payout_rows(), max_size=2)),
            "extra": draw(st.lists(rupees(signed=False), max_size=2)),
        }
        for _ in range(draw(st.integers(min_value=1, max_value=3)))
    ]


# ---------------------------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db():
    """One autocommit connection for the whole module, and the schema it reads.

    Autocommit rather than the default transaction, and that is load-bearing: `migrate.run()` opens
    its own connection and runs DDL -- `ALTER TABLE ... SET NOT NULL`, `DROP VIEW ... CASCADE` --
    against the very objects this connection reads. A reader left idle in a transaction holds an
    `ACCESS SHARE` lock on everything it touched, which is exactly what turns one of those
    statements into a wait and this test into a hang.

    Module-scoped because Hypothesis re-enters the test body per example; a per-example connection
    would be a connection per example for no gain.
    """
    migrate.run()
    with conn() as c:
        c.autocommit = True
        yield c
        clear(c)


def rows(c, sql, params=()):
    return c.execute(sql, params).fetchall()


def scalar(c, sql, params=()):
    return c.execute(sql, params).fetchone()["v"]


def clear(c):
    c.execute("TRUNCATE " + SEEDED_TABLES + " RESTART IDENTITY CASCADE")


def seed(c, ledger):
    """Write the generated ledger as the pre-migration database, naming only legacy columns.

    The rupee columns only -- the same ones `affiliates.py`'s live writers name: `on_payment`
    inserts the payment at line 122 and the commission at line 144, `on_refund` the adjustment at
    line 155 and `run_payouts` the payout at line 401. So the rows land with every `*_minor` column
    NULL and every currency column on its `DEFAULT 'INR'`, which is the state R7.2 and R7.3 are
    about: a row written by code that predates the money representation, waiting for the next
    startup to migrate it.

    `status` and `adjustment_reason` are named too, because they are not amounts and `006`'s
    `commissions_adjustment_reason_check` requires the pair to agree. `on_refund` does not name the
    reason yet and so cannot write an `adjustment` row at all until task 7.2 rewrites it; seeding
    the row the fixed writer will produce is what keeps the `payable` bucket of R7.6 non-empty
    here.

    Returns the ledger with each creator's affiliate id filled in, so the caller can compute the
    expected `affiliate_stats` totals without reading them back out of the database.
    """
    for index, creator in enumerate(ledger):
        creator["id"] = scalar(
            c,
            "INSERT INTO affiliates (name, email) VALUES (%s, %s) RETURNING id AS v",
            ("Property 10 creator " + str(index), "c36-" + str(index) + "@vyomquant.test"),
        )
        for j, row in enumerate(creator["commissions"]):
            payment_id = "p36-" + str(index) + "-" + str(j)
            email = "u36-" + str(index) + "-" + str(j) + "@vyomquant.test"
            c.execute(
                "INSERT INTO payments (payment_id, user_email, amount_inr, plan)"
                " VALUES (%s, %s, %s, 'pro')",
                (payment_id, email, row["payment"]),
            )
            c.execute(
                "INSERT INTO commissions (affiliate_id, payment_id, user_email, base_inr,"
                " rate_pct, amount_inr, status, adjustment_reason)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (creator["id"], payment_id, email, row["base"], row["rate_pct"], row["amount"],
                 row["status"], row["reason"]),
            )
        for j, amount in enumerate(creator["extra"]):
            c.execute(
                "INSERT INTO payments (payment_id, user_email, amount_inr, plan)"
                " VALUES (%s, %s, %s, 'pro')",
                ("x36-" + str(index) + "-" + str(j),
                 "e36-" + str(index) + "-" + str(j) + "@vyomquant.test", amount),
            )
        for j, row in enumerate(creator["payouts"]):
            c.execute(
                "INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr, status)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (creator["id"], "2099-" + str(j + 1).rjust(2, "0"),
                 row["gross"], row["tds"], row["net"], row["status"]),
            )
    return ledger


# ---------------------------------------------------------------------------------------------
# The two things compared across applications
# ---------------------------------------------------------------------------------------------

COLUMNS_SQL = """
SELECT table_name, column_name, ordinal_position, data_type, is_nullable, column_default,
       character_maximum_length, numeric_precision, numeric_scale
  FROM information_schema.columns
 WHERE table_schema = 'public'
 ORDER BY table_name, ordinal_position"""

CONSTRAINTS_SQL = """
SELECT rel.relname AS table_name, con.conname, pg_get_constraintdef(con.oid) AS definition
  FROM pg_constraint con
  JOIN pg_class rel ON rel.oid = con.conrelid
  JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
 WHERE nsp.nspname = 'public'
 ORDER BY 1, 2, 3"""

INDEXES_SQL = """
SELECT tablename, indexname, indexdef
  FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1, 2"""

VIEWS_SQL = """
SELECT rel.relname AS view_name, pg_get_viewdef(rel.oid, true) AS definition
  FROM pg_class rel
  JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
 WHERE nsp.nspname = 'public' AND rel.relkind = 'v'
 ORDER BY 1"""


def shape(c):
    """The schema as the migration leaves it: columns, constraints, indexes, view definitions.

    Views are in `information_schema.columns` as well as in `VIEWS_SQL`, so a view that came back
    from a rebuild with a column renamed, retyped or moved is caught by name and by position as
    well as by its `pg_get_viewdef` text.
    """
    return {
        "columns": rows(c, COLUMNS_SQL),
        "constraints": rows(c, CONSTRAINTS_SQL),
        "indexes": rows(c, INDEXES_SQL),
        "views": rows(c, VIEWS_SQL),
    }


def values(c):
    """Every money row, minor-unit columns and currency codes, with the legacy columns beside them.

    The legacy columns are in the snapshot deliberately: R7.4 is about the minor-unit values, but a
    second application that rewrote a rupee value -- or a mirror CHECK that let one drift -- would
    be just as wrong and would not show in a comparison of the new columns alone.
    """
    return {
        "payments": rows(c, "SELECT payment_id, amount_inr, amount_minor, currency"
                            " FROM payments ORDER BY payment_id"),
        "commissions": rows(c, "SELECT id, amount_inr, base_inr, amount_minor, base_minor,"
                               " src_amount_minor, src_base_minor, amount_currency, src_currency,"
                               " status FROM commissions ORDER BY id"),
        "payouts": rows(c, "SELECT id, gross_inr, tds_inr, net_inr, gross_minor, tds_minor,"
                           " net_minor, currency, status FROM payouts ORDER BY id"),
        "stats": rows(c, "SELECT id, pending_inr, payable_inr, paid_out_inr, pending_minor,"
                         " payable_minor, paid_out_minor FROM affiliate_stats_minor ORDER BY id"),
        "counts": rows(c, "SELECT 'payments' AS t, count(*) AS n FROM payments"
                          " UNION ALL SELECT 'commissions', count(*) FROM commissions"
                          " UNION ALL SELECT 'payouts', count(*) FROM payouts"
                          " UNION ALL SELECT 'affiliates', count(*) FROM affiliates"
                          " ORDER BY 1"),
    }


def totals(c, table, column):
    """One column's total, as the database reports it, with an empty table reading zero.

    The table is a parameter rather than being looked up from the column name, and it has to be:
    `amount_inr` and `amount_minor` each name a column on `payments` *and* on `commissions`, so a
    lookup by column name alone would read the payments total four times and never the commissions
    one -- a test that passed while a whole table went unchecked.
    """
    return scalar(c, "SELECT coalesce(sum(" + column + "), 0) AS v FROM " + table)


# ---------------------------------------------------------------------------------------------
# Property 10
# ---------------------------------------------------------------------------------------------


@settings(max_examples=30, deadline=None)
@given(ledger=ledgers(), repeats=st.integers(min_value=1, max_value=3))
def test_the_money_migration_is_idempotent_and_conserves_every_total(db, ledger, repeats):
    """Property 10. R7.2, R7.3, R7.4, R7.6, R7.7, R22.6.

    `repeats` is the n of "for any number of applications n >= 1": the snapshot is taken after the
    application that migrates these rows and compared against the state after `repeats` more. The
    schema already exists when the test starts -- it has to, for the rows to be insertable -- so
    "the first application" here means the first one that sees these rows, which is the application
    R7.4 is about. Every row is inserted with its `*_minor` columns NULL, so each guarded `UPDATE`
    in `005` matches it exactly once however many times the file runs.
    """
    clear(db)
    seed(db, ledger)

    # Pre-migration, from the database rather than from the ledger: R7.7 compares the migrated
    # total against the rupee total *as it stood before*, so a migration that moved a rupee value
    # on its way past has to fail here rather than be compared against its own output.
    before = {(table, legacy): totals(db, table, legacy) for table, _, legacy in MINOR_COLUMNS}

    migrate.run()
    first, first_shape = values(db), shape(db)

    for _ in range(repeats):
        migrate.run()

    # R7.4, and the row counts and legacy columns inside `values()`: n applications leave what one
    # application left, down to every column of every row and the three row counts.
    assert values(db) == first
    # Columns, constraints, indexes and all five view definitions, unmoved.
    assert shape(db) == first_shape

    # R7.3 at row level, and R7.7 with no residue: `money.from_major` is the Python twin `005`
    # names, and the rupee source has scale 2, so the agreement is exact rather than within one
    # minor unit. Asserted per row, so a failure names the row rather than a total.
    for row in first["payments"]:
        assert row["amount_minor"] == money.from_major(row["amount_inr"], "INR").minor, row
    for row in first["commissions"]:
        amount = money.from_major(row["amount_inr"], "INR").minor
        base = money.from_major(row["base_inr"], "INR").minor
        assert (row["amount_minor"], row["src_amount_minor"]) == (amount, amount), row
        assert (row["base_minor"], row["src_base_minor"]) == (base, base), row
    for row in first["payouts"]:
        for minor, legacy in (("gross_minor", "gross_inr"), ("tds_minor", "tds_inr"),
                              ("net_minor", "net_inr")):
            assert row[minor] == money.from_major(row[legacy], "INR").minor, (minor, row)

    # R7.2: every migrated row reads INR on every currency column, and none is left NULL.
    for row in first["payments"] + first["payouts"]:
        assert row["currency"] == "INR", row
    for row in first["commissions"]:
        assert (row["amount_currency"], row["src_currency"]) == ("INR", "INR"), row

    # R7.7 at column level: each minor-unit total is the pre-migration rupee total times one
    # hundred. Separate from the per-row assertion above, because a conserved total built from
    # rows that moved against each other is the failure a sum alone cannot see and a sum is the
    # form the requirement is written in.
    for table, minor, legacy in MINOR_COLUMNS:
        assert totals(db, table, minor) == before[(table, legacy)] * 100, (table, minor, legacy)
        assert totals(db, table, legacy) == before[(table, legacy)], (table, legacy)

    # R7.6: the `affiliate_stats` totals, against the ledger rather than against a second query
    # over the same columns. `payable` and `adjustment` share a bucket and `paid`, `pending` and
    # `clawed_back` do not, so a view that lost the `adjustment` half -- the negative clawback
    # rows -- fails here.
    stats = {row["id"]: row for row in first["stats"]}
    for creator in ledger:
        expected = expected_totals(creator)
        row = stats[creator["id"]]
        for name, minor in expected.items():
            assert row[name + "_minor"] == minor, (creator["id"], name, row)
            assert row[name + "_inr"] == money.to_major(money.Money(minor, "INR")), (name, row)


def expected_totals(creator):
    """What `affiliate_stats` must report for one generated creator, computed from the ledger.

    The three buckets are `010`'s, and each is a decision this property has to hold the view to:
    `pending` alone; `payable` *and* `adjustment`, which is what makes a refund clawback reduce
    what is owed instead of being invisible until the payout runs; and `payouts.net_minor` for
    `paid` payouts only, net of TDS, which is what the creator actually received.
    """
    def total(amounts):
        return sum(money.from_major(amount, "INR").minor for amount in amounts)

    return {
        "pending": total(
            row["amount"] for row in creator["commissions"] if row["status"] == "pending"
        ),
        "payable": total(
            row["amount"] for row in creator["commissions"]
            if row["status"] in ("payable", "adjustment")
        ),
        "paid_out": total(
            row["net"] for row in creator["payouts"] if row["status"] == "paid"
        ),
    }


@settings(max_examples=5, deadline=None)
@given(repeats=st.integers(min_value=1, max_value=3))
def test_repeated_application_against_an_empty_schema_changes_nothing(db, repeats):
    """R7.4 and R22.9 with no rows to migrate, which is the case a guarded backfill cannot help.

    With every table empty every `UPDATE` in `005` matches nothing, so this test is entirely about
    the DDL: the `ALTER TABLE` promotions, the `DROP CONSTRAINT`/`ADD` pairs, the partial indexes,
    and `010`'s four `DROP VIEW CASCADE` then `CREATE OR REPLACE` pairs. It is also the boot a
    fresh deployment performs, so a file that only converges once there is data to be guarded on
    would fail here.
    """
    clear(db)
    migrate.run()
    first, first_shape = values(db), shape(db)

    for _ in range(repeats):
        migrate.run()

    assert values(db) == first
    assert shape(db) == first_shape


# ---------------------------------------------------------------------------------------------
# The tie behaviour, asked of the database
# ---------------------------------------------------------------------------------------------

#: A rupee value with exactly three decimals, the last of them 5, is exactly a tie for
#: `inr_to_minor`: `v * 100` lands on a half. Three decimals is also the smallest scale that
#: produces one, since a `NUMERIC(12,2)` source never can.
TIE_TEXT = st.builds(
    lambda sign, whole, tenths, hundredths: sign + str(whole) + "." + tenths + hundredths + "5",
    st.sampled_from(("", "-")),
    st.integers(min_value=0, max_value=10 ** 10 - 1),
    st.sampled_from("0123456789"),
    st.sampled_from("0123456789"),
)


@settings(max_examples=200, deadline=None)
@given(text=TIE_TEXT)
def test_inr_to_minor_rounds_every_tie_away_from_zero(db, text):
    """R7.3, and the half of it only PostgreSQL can answer for.

    Four assertions, in that order for a reason: "the two agree" is the weakest of them and would
    hold if both rounded the wrong way. So the generated value is first shown to be a genuine tie,
    since a strategy that drifted into generating ordinary values would leave the rest of the test
    passing over nothing. Then the database's answer is pinned to the magnitude rounded *up* and to
    the sign of the input, which is "half away from zero" stated without reference to Python at
    all. Only then is Python compared against it, through `money.from_major` and then through
    `ROUND_HALF_UP` directly -- the first because `005`'s claim is about the function the
    application actually calls, the second because `from_major` could agree with the database while
    both disagreed with the rounding mode the comment names.

    `money.from_major` rather than a bare `Decimal.to_integral_value` call, because the claim in
    `005`'s comments is about the function the application actually uses.
    """
    value = Decimal(text)
    scaled = value.scaleb(2)
    assert scaled - scaled.to_integral_value(rounding=ROUND_DOWN) in (
        Decimal("0.5"), Decimal("-0.5"),
    ), text

    from_db = scalar(db, "SELECT inr_to_minor(%s) AS v", (value,))

    assert abs(Decimal(from_db)) == scaled.copy_abs() + Decimal("0.5"), (text, from_db)
    assert (from_db < 0) == (value < 0), (text, from_db)
    assert from_db == money.from_major(value, "INR").minor, (text, from_db)
    assert from_db == int(scaled.to_integral_value(rounding=ROUND_HALF_UP)), (text, from_db)


@pytest.mark.parametrize("text, minor", [
    ("0.005", 1), ("-0.005", -1),      # the smallest tie there is, and its negation
    ("0.015", 2), ("-0.015", -2),      # away from zero, not to even: 1.5 -> 2 and -1.5 -> -2
    ("0.025", 3), ("-0.025", -3),      # to even would give 2 and -2 here
    ("2.345", 235), ("-2.345", -235),  # the clawback shape: a real amount, negated
    ("0.004", 0), ("-0.004", 0),       # just below a tie, and the only pair that rounds to zero
    ("0.006", 1), ("-0.006", -1),      # just above
    ("2499.00", 249900), ("-2499.00", -249900),  # the scale the backfill actually reads: no tie
])
def test_rounding_holds_at_and_around_every_documented_tie(db, text, minor):
    """R7.3, named rather than generated. The cases `005`'s own comment block claims.

    Seven pairs: four ties, the two values either side of the smallest one, and a two-decimal
    amount of the scale the backfill actually reads. The near-ties are not padding -- they are what
    distinguishes "rounds ties away from zero" from "rounds everything away from zero", which a
    `ceil` would also satisfy at every tie above.

    `0.025` is the pair that separates the two plausible rounding modes: half away from zero gives
    3 and half to even gives 2, and PostgreSQL's `round()` is half to even for `double precision`
    and half away from zero for `numeric`. `inr_to_minor` takes `NUMERIC`, so a future edit that
    let a float in -- a cast, a `::real`, an argument type change -- lands on the wrong answer here
    with the reason attached.
    """
    assert scalar(db, "SELECT inr_to_minor(%s) AS v", (Decimal(text),)) == minor
    assert money.from_major(Decimal(text), "INR").minor == minor


def test_inr_to_minor_is_null_in_null_out(db):
    """`005` declares the function STRICT, which is what keeps a NULL amount from becoming a zero.

    The guarded backfill rests on it: `WHERE amount_minor IS NULL` only identifies unmigrated rows
    while a NULL rupee value cannot produce a migrated `0`.
    """
    assert scalar(db, "SELECT inr_to_minor(NULL::numeric) AS v") is None


# ---------------------------------------------------------------------------------------------
# Guards: the premises the property rests on
# ---------------------------------------------------------------------------------------------


def test_affiliate_stats_keeps_the_eleven_columns_002_defines(db):
    """R7.5 and R7.6, and the permanent startup failure a widened view would cause.

    `002` ends with a `CREATE OR REPLACE VIEW affiliate_stats` of these eleven columns and
    re-executes before `010` on every boot. PostgreSQL appends to a view but refuses to narrow one
    (`cannot drop columns from view`), so a twelfth column added here applies cleanly on the boot
    that adds it and makes `002` raise on the next -- for ever, and unreachable through an
    application that will not start. The `*_minor` siblings therefore live on
    `affiliate_stats_minor`, which `002` has never heard of, and this test is what keeps them
    there.

    Equality in `002`'s order, not containment: position is part of what `CREATE OR REPLACE VIEW`
    matches on, so a reordering fails `002` exactly as an extra column would.
    """
    names = [
        row["column_name"]
        for row in rows(db, COLUMNS_SQL)
        if row["table_name"] == "affiliate_stats"
    ]
    assert names == list(AFFILIATE_STATS_COLUMNS), names


def test_affiliate_stats_minor_carries_the_eleven_plus_the_three_siblings(db):
    """R7.6. Where the minor-unit totals went, and that `affiliate_stats` is a prefix of them.

    A prefix, so `affiliate_stats` inherits these types unchanged rather than restating the
    arithmetic -- one definition of each total, so `pending_inr` cannot drift from `pending_minor`.
    """
    names = [
        row["column_name"]
        for row in rows(db, COLUMNS_SQL)
        if row["table_name"] == "affiliate_stats_minor"
    ]
    assert names[: len(AFFILIATE_STATS_COLUMNS)] == list(AFFILIATE_STATS_COLUMNS), names
    assert names[len(AFFILIATE_STATS_COLUMNS):] == ["pending_minor", "payable_minor",
                                                    "paid_out_minor"], names


def test_the_shape_fingerprint_sees_the_objects_this_property_is_about(db):
    """A guard on the comparisons above: an empty fingerprint would make them vacuously equal.

    Names the four views `010` builds and the eight `*_minor` columns `005` adds, so a file that
    stopped creating one of them fails here with the missing name instead of passing an equality
    between two identical absences.
    """
    found = shape(db)
    view_names = [row["view_name"] for row in found["views"]]
    for view in VIEWS:
        assert view in view_names, (view, view_names)

    columns = {(row["table_name"], row["column_name"]) for row in found["columns"]}
    for table, minor, _legacy in MINOR_COLUMNS:
        assert (table, minor) in columns, (table, minor)
    for table, code in CURRENCY_COLUMNS:
        assert (table, code) in columns, (table, code)

    indexes = {row["indexname"] for row in found["indexes"]}
    assert {"uq_commissions_live_payment", "uq_commissions_adjustment"} <= indexes, indexes
    assert any(row["conname"] == "payments_currency_mirror" for row in found["constraints"])


def test_the_generated_rupee_values_are_the_column_the_backfill_reads():
    """A guard on the generator: a value the database could not hold proves nothing about it.

    `NUMERIC(12,2)` is twelve digits with two after the point. A draw wider than that would raise
    `numeric field overflow` on insert, which would look like a failing property rather than a
    strategy reaching outside the schema -- and a draw at a *coarser* scale would quietly stop
    exercising the two-decimal exactness R7.7 depends on.

    INR's exponent is asserted from `money.EXPONENTS` rather than written as 2, because that table
    is what makes "minor unit" mean paise here. It is also the only use this file has for the
    currency half of the shared strategy: every row the migration touches is INR, so there is no
    currency to draw, and R7.2 is the assertion that the migration says INR rather than an input.
    """
    bound = money.to_major(money.Money(COLUMN_MAX_MINOR, "INR"))
    assert bound == Decimal("9999999999.99")
    assert money.from_major(bound, "INR").minor == COLUMN_MAX_MINOR
    assert money.EXPONENTS["INR"] == 2


def test_the_generated_ledger_reaches_every_bucket_the_property_partitions_on():
    """Generator health, in the sense that decides whether Property 10 means anything.

    Every list in `ledgers()` may be empty and every status is a draw, so the strategy has a
    degenerate corner -- creators with no rows at all -- in which the property holds for no reason.
    A later edit that shrank the space towards that corner would leave every assertion above
    passing over nothing. So the draws are collected and the buckets the property actually
    partitions on are each required to appear:

      * all five commission statuses, because `affiliate_stats` routes them to three different
        places and a status never drawn is a branch of R7.6 never checked;
      * `paid` payouts, since `paid_out_minor` reads no other kind;
      * a negative commission amount, which is the clawback row and the only negative value the
        backfill sees;
      * a payment with no commission, which is the row `005`'s payments `UPDATE` reaches alone;
      * both `NUMERIC(12,2)` bounds, which the filter in `paise()` removes and the explicit branch
        beside it puts back -- if that branch is ever dropped this is where it shows.

    Cheap: it draws ledgers and runs no migration, so the example count here costs a few hundred
    dictionary builds rather than a few hundred startups.
    """
    statuses, payout_statuses, amounts, extras = set(), set(), set(), []

    @settings(max_examples=300, deadline=None)
    @given(ledger=ledgers())
    def collect(ledger):
        for creator in ledger:
            for row in creator["commissions"]:
                statuses.add(row["status"])
                amounts.add(money.from_major(row["amount"], "INR").minor)
            for row in creator["payouts"]:
                payout_statuses.add(row["status"])
            extras.append(len(creator["extra"]))

    collect()

    assert statuses == set(COMMISSION_STATUSES), statuses
    assert payout_statuses == set(PAYOUT_STATUSES), payout_statuses
    assert any(minor < 0 for minor in amounts), sorted(amounts)[:5]
    assert any(minor > 0 for minor in amounts)
    assert 0 in amounts
    assert {COLUMN_MAX_MINOR, -COLUMN_MAX_MINOR} <= amounts, max(amounts)
    assert any(count > 0 for count in extras), extras
