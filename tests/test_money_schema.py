"""Example tests for the money schema `005_money_multicurrency.sql` installs (spec task 2.5).

Requirements 6.1, 6.2 and 7.5. Example-based by design: the subject is the shape of three tables,
which does not vary with generated input. The *value* half of the migration -- that the backfill
is idempotent and conserves every total -- is Property 10 (task 3.6), not this file.

### Why applying the migration twice is the assertion that matters here

`migrate.run()` executes

    for f in sorted(SQL_DIR.glob("*.sql")): c.execute(f.read_text())

unconditionally on **every** application startup, and not just the new files -- every file, from
`001` onward. `002_affiliates_referrals_launch.sql` ends with

    CREATE OR REPLACE VIEW affiliate_stats AS ... sum(amount_inr) ... sum(net_inr) ...

So consider the obvious way to move to minor units: replace `commissions.amount_inr` with
`commissions.amount_minor` and drop the old column. `002` would then stop compiling, `migrate.run()`
would raise, and the application would fail to start -- not once, but on every boot from then on,
recoverable only by hand-editing a database that can no longer be reached through the application.

A single application of the migration cannot see that, because the first run is what creates the
schema in the first place. Applying it a second time is the smallest thing that can, and that is
the whole reason this file exists. `test_applying_the_migration_twice_succeeds` is the test; the
digest check beside it is its precondition, since "additive" is only meaningful relative to
baseline files whose bytes have not moved.
"""
from pathlib import Path

import pytest

from growth_api.app import migrate
from growth_api.app.db import conn, q

# The pinned SHA-256 of each baseline file, borrowed rather than copied. A second copy of four
# digests is a second thing to update, and two copies can disagree -- at which point "unchanged"
# stops having a single meaning. `test_repo_state.py` owns them.
from test_repo_state import BASELINE_DIGESTS, lf_digest

SQL_DIR = Path(__file__).resolve().parent.parent / "growth_api" / "app" / "sql"

MONEY_FILE = SQL_DIR / "005_money_multicurrency.sql"

# ---------------------------------------------------------------------------------------------
# What 005 actually produces
# ---------------------------------------------------------------------------------------------
# Nullability below is taken from the applied file, and it departs from the design's sketch on
# purpose. The sketch promotes `commissions.amount_minor` to NOT NULL; `005` promotes the currency
# columns only, and the reason is in its own comment block:
#
#   `on_payment`, `on_refund` and `run_payouts` in `affiliates.py` insert into these three tables
#   naming only the NUMERIC columns -- `(payment_id, user_email, amount_inr, plan)` at
#   affiliates.py:122 and the two beside it -- and those writers stay live until tasks 7.1, 7.2
#   and 13 rewrite them. A currency column survives that because `DEFAULT 'INR'` supplies the
#   value the writer omits. An amount column cannot: there is no honest constant for an amount,
#   `DEFAULT 0` would book a payment as free, and PostgreSQL has no derived default. Promoting
#   `amount_minor` to NOT NULL today would let the application start and then raise on every
#   payment -- quieter than a startup crash, and therefore worse.
#
# So: the currency columns are NOT NULL and defaulted, the `*_minor` amounts are nullable with no
# default at all, and `TestPreFeatureWritersStillWork` below is what holds that pair of decisions
# in place. Asserting the sketch instead would fail against the deliberate choice.

#: A minor-unit amount: BIGINT, nullable, and deliberately *without* a default.
AMOUNT = {"data_type": "bigint", "is_nullable": "YES", "default": None}

#: An ISO 4217 code: CHAR(3), NOT NULL, defaulted to INR for the writers that predate the column.
CODE = {"data_type": "character", "length": 3, "is_nullable": "NO", "default": "'INR'"}

#: Everything 005 adds, keyed by (table, column). Enumerated rather than counted: `006`, `007` and
#: beyond add their own columns to these tables, so a test phrased as a count or as an exact set
#: would fail on a later file that is none of its business.
MONEY_COLUMNS = {
    ("payments", "amount_minor"): AMOUNT,
    ("payments", "currency"): CODE,

    ("commissions", "amount_minor"): AMOUNT,
    ("commissions", "base_minor"): AMOUNT,
    ("commissions", "src_amount_minor"): AMOUNT,
    ("commissions", "src_base_minor"): AMOUNT,
    ("commissions", "amount_currency"): CODE,
    ("commissions", "src_currency"): CODE,
    # The Fx_Rate_Record copied onto the row. All four are NULL when the source and settlement
    # currencies match, which is every row today, so nullable is the only option available.
    ("commissions", "fx_rate"): {
        "data_type": "numeric", "precision": 20, "scale": 10,
        "is_nullable": "YES", "default": None,
    },
    ("commissions", "fx_source"): {"data_type": "text", "is_nullable": "YES", "default": None},
    ("commissions", "fx_observed_at"): {
        "data_type": "timestamp with time zone", "is_nullable": "YES", "default": None,
    },
    ("commissions", "fx_rate_date"): {"data_type": "date", "is_nullable": "YES", "default": None},

    ("payouts", "gross_minor"): AMOUNT,
    ("payouts", "tds_minor"): AMOUNT,
    ("payouts", "net_minor"): AMOUNT,
    ("payouts", "currency"): CODE,
}

MONEY_TABLES = ("payments", "commissions", "payouts")

#: The legacy rupee columns 005 keeps. The first two of these are the ones `002`'s view reads, so
#: they are load-bearing for startup; the rest are read by `dashboard.py`, the weekly report in
#: `main.py` and 005's own mirror CHECKs.
LEGACY_RUPEE_COLUMNS = (
    ("commissions", "amount_inr"),
    ("payouts", "net_inr"),
    ("payments", "amount_inr"),
    ("commissions", "base_inr"),
    ("payouts", "gross_inr"),
    ("payouts", "tds_inr"),
)


@pytest.fixture(scope="module", autouse=True)
def migrated():
    """One application is enough to have a schema to inspect; the second-run test does its own."""
    migrate.run()


def columns_of(table):
    """information_schema for one table, keyed by column name."""
    rows = q(
        """SELECT column_name, data_type, is_nullable, column_default,
                  character_maximum_length, numeric_precision, numeric_scale
             FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s""",
        (table,),
    )
    return {r["column_name"]: r for r in rows}


def ids(pairs):
    return [t + "." + c for t, c in pairs]


class TestMoneyColumns:
    """R6.1, R6.2: every monetary value in these three tables has a minor-unit integer and a code."""

    @pytest.mark.parametrize("key", list(MONEY_COLUMNS), ids=ids(MONEY_COLUMNS))
    def test_column_has_the_expected_type_and_nullability(self, key):
        table, column = key
        want = MONEY_COLUMNS[key]
        found = columns_of(table)
        assert column in found, (table, column, sorted(found))
        row = found[column]

        assert row["data_type"] == want["data_type"], (key, row["data_type"])
        assert row["is_nullable"] == want["is_nullable"], (key, row["is_nullable"])

        if want["default"] is None:
            # Stated, not incidental: a defaulted amount column is the silent-zero bug 005's
            # comment rejects, and it would read as a free payment rather than a missing one.
            assert row["column_default"] is None, (key, row["column_default"])
        else:
            # `'INR'::bpchar` is how PostgreSQL renders `DEFAULT 'INR'` on a CHAR(3) column. The
            # prefix is the part that is ours; the cast is the server's rendering, and pinning it
            # would be pinning a detail of the server version.
            assert (row["column_default"] or "").startswith(want["default"]), \
                (key, row["column_default"])

        if "length" in want:
            assert row["character_maximum_length"] == want["length"], key
        if "precision" in want:
            assert row["numeric_precision"] == want["precision"], key
            assert row["numeric_scale"] == want["scale"], key

    @pytest.mark.parametrize("table", MONEY_TABLES)
    def test_every_amount_is_paired_with_a_currency_that_scales_it(self, table):
        """R6.1. An amount in minor units without a code is not a Money_Amount, it is an integer.

        Phrased over whatever `*_minor` columns the table actually carries rather than over the
        expected list, so a later migration that adds a bare amount column to one of these three
        tables fails here instead of shipping an unscaled number.
        """
        found = columns_of(table)
        amounts = sorted(c for c in found if c.endswith("_minor"))
        codes = sorted(c for c in found if "currency" in c)
        assert amounts, (table, "no minor-unit amount column")
        assert codes, (table, amounts, "amounts with no currency column to scale them")

    @pytest.mark.parametrize("key", LEGACY_RUPEE_COLUMNS, ids=ids(LEGACY_RUPEE_COLUMNS))
    def test_the_legacy_rupee_column_is_retained(self, key):
        """R7.5. The additive half of the constraint this file's docstring opens with.

        `commissions.amount_inr` and `payouts.net_inr` are read by `002`'s `affiliate_stats`, so
        dropping either breaks startup permanently. The others are read by `dashboard.py`, the
        weekly report and 005's mirror CHECKs, so dropping one breaks a page instead.
        """
        table, column = key
        assert column in columns_of(table), (table, column)


class TestPreFeatureWritersStillWork:
    """R7.5 as the writers experience it: the schema change is invisible to code that predates it.

    Each insert names exactly the columns the live writer in `affiliates.py` names today -- line
    122 for payments, 144 for commissions, 401 for payouts -- so these fail if `*_minor` is ever
    promoted to NOT NULL without those writers being rewritten in the same migration. That is the
    failure mode 005 chose against: the application would start, and then raise on every payment.

    Work happens inside one transaction that is rolled back, so no row survives the test. The
    alternative, truncating these tables, would reach outside this module's business.
    """

    @pytest.fixture
    def rolled_back(self):
        with conn() as c:
            try:
                yield c
            finally:
                c.rollback()

    def test_a_legacy_insert_succeeds_and_lands_as_inr(self, rolled_back):
        c = rolled_back
        affiliate = c.execute(
            "INSERT INTO affiliates (name, email) VALUES (%s, %s) RETURNING id",
            ("Task 2.5 probe", "task25-probe@vyomquant.in"),
        ).fetchone()["id"]

        c.execute(
            "INSERT INTO payments (payment_id, user_email, amount_inr, plan)"
            " VALUES (%s, %s, %s, %s)",
            ("pay_task25", "u@vyomquant.in", "2499.00", "pro"),
        )
        c.execute(
            "INSERT INTO commissions (affiliate_id, payment_id, user_email, base_inr, rate_pct,"
            " amount_inr) VALUES (%s, %s, %s, %s, %s, %s)",
            (affiliate, "pay_task25", "u@vyomquant.in", "2499.00", "20.00", "499.80"),
        )
        c.execute(
            "INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr)"
            " VALUES (%s, %s, %s, %s, %s)",
            (affiliate, "2099-01", "499.80", "0", "499.80"),
        )

        # The default supplies what the writer omitted, so the NOT NULL promotion costs it nothing.
        payment = c.execute(
            "SELECT currency, amount_minor FROM payments WHERE payment_id = 'pay_task25'"
        ).fetchone()
        commission = c.execute(
            "SELECT amount_currency, src_currency, amount_minor, base_minor"
            " FROM commissions WHERE payment_id = 'pay_task25'"
        ).fetchone()
        payout = c.execute(
            "SELECT currency, net_minor FROM payouts WHERE period = '2099-01'"
        ).fetchone()

        assert payment["currency"] == "INR"
        assert commission["amount_currency"] == "INR" and commission["src_currency"] == "INR"
        assert payout["currency"] == "INR"

        # And the amount columns are reached by the next startup's backfill, not by this insert.
        # A NOT NULL amount column would have made every statement above raise instead.
        assert payment["amount_minor"] is None
        assert commission["amount_minor"] is None and commission["base_minor"] is None
        assert payout["net_minor"] is None


class TestTheMigrationStillComposesWithTheBaseline:
    """R7.5. The digest check is the precondition; the second application is the real assertion."""

    @pytest.mark.parametrize("name", sorted(BASELINE_DIGESTS))
    def test_the_baseline_file_is_unedited(self, name):
        """001-004 keep their meaning, so the money change had to be additive to be legal at all."""
        path = SQL_DIR / name
        assert path.is_file(), name
        assert lf_digest(path) == BASELINE_DIGESTS[name], name

    def test_the_money_migration_declares_itself_idempotent(self):
        """The marker that makes a second application safe, on the file this task is about."""
        text = MONEY_FILE.read_text(encoding="utf-8").upper()
        assert "IF NOT EXISTS" in text or "CREATE OR REPLACE" in text

    def test_applying_the_migration_twice_succeeds(self):
        """R7.5, and the reason this module exists -- see the file docstring.

        The second call is what proves `002`'s `affiliate_stats` still compiles over
        `commissions.amount_inr` and `payouts.net_inr` after 005. The first call cannot: it is the
        call that builds the schema. A 005 that dropped either column would leave `migrate.run()`
        raising here, which in production is an application that never starts again.
        """
        first = migrate.run()
        second = migrate.run()

        # The file was in both runs, so neither call skipped it on its way to succeeding.
        assert MONEY_FILE.name in first
        assert MONEY_FILE.name in second
        # Same files, same order, both times: apply order is the sorted name, nothing else.
        assert first == second

        # Membership, not equality or length: 006 onward land in this directory while this test
        # stands, and the baseline prefix plus 005 is the whole of what this task claims.
        for name in list(sorted(BASELINE_DIGESTS)) + [MONEY_FILE.name]:
            assert name in second, (name, second)
        assert second[: len(BASELINE_DIGESTS)] == sorted(BASELINE_DIGESTS), second

    def test_the_view_that_forces_the_additive_shape_is_still_queryable(self):
        """R7.5. `migrate.run()` recreated `affiliate_stats` above; this resolves it.

        Asserted over the cursor's column names rather than over a row, so the test says something
        on an empty `affiliates` table too: naming the three totals forces the view to compile, and
        a dropped rupee column would fail here with an undefined column instead of no rows. They
        are asserted by name because `010_views.sql` is required to keep these names --
        `dashboard.py`, `/admin/affiliates` and the weekly report all read them -- so this test
        survives the redefinition over minor units.
        """
        with conn() as c:
            cur = c.execute("SELECT pending_inr, payable_inr, paid_out_inr FROM affiliate_stats")
            names = [d.name for d in cur.description]
        assert names == ["pending_inr", "payable_inr", "paid_out_inr"]


def test_the_money_migration_is_a_new_file_not_an_edit():
    """A guard on this module's own premise, and on R7.1: 005 is additional, never an edit."""
    assert MONEY_FILE.is_file()
    assert MONEY_FILE.name not in BASELINE_DIGESTS
