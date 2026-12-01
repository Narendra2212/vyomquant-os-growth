"""The payout engine: minor-unit aggregation, both money representations, holds (task 13.1).

Feature: saas-data-integration
Validates: Requirements 6.7, 6.8, 11.2, 12.4, 21.7

THREE OF THESE TESTS FAIL AGAINST THE ENGINE AS IT STOOD BEFORE 13.1, AND THAT IS HOW THEY WERE
CHOSEN. `run_payouts` summed `commissions.amount_inr`, and `commissions_currency_mirror` only
constrains that column to mirror the minor units *when `amount_currency` is INR* -- so for any
other currency `amount_inr` held whatever was written and adding it up mixed two currencies into
one total. The three discriminating cases:

  * `test_a_settlement_currency_payout_is_summed_over_minor_units` strikes a USD commission whose
    `amount_inr` is 1.00 and whose `amount_minor` is 500000. Summing the NUMERIC column leaves the
    creator under `AFF_MIN_PAYOUT_INR` and produces no payout at all; summing minor units pays
    $5,000. The assertion is simply that the row exists.
  * `test_a_commission_outside_settlement_currency_is_neither_summed_nor_attached` gives one
    creator 1,200 INR and a 9,000.00-labelled USD commission. The old sum reads 10,200 and marks
    the USD row settled by an INR payout that never counted it.
  * `test_the_tds_year_to_date_counts_only_settlement_currency_payouts` puts a $50,000 payout in
    the same financial year as a 1,500 INR run. Totalling `gross_inr` across currencies pushes the
    creator over the 20,000 TDS threshold on money that was never INR.

THE HOLD TESTS ARE ABOUT A ROW EXISTING, NOT ABOUT A ROW BEING ABSENT. Before 13.1 `run_payouts`
never asked whether a creator could be paid: it booked every payout as `to_pay`, and an admin
found the gap at the bank rather than on the row. R12.4 wants the statement struck anyway, with
`status='held'` and a reason -- so each hold test asserts the gross, TDS and net are all present
and correct, not just that the status changed.

`test_a_refund_against_a_held_payout_still_claws_the_money_back` is the one that caught a defect
in 13.1's first draft. That draft left a held payout's commissions `payable` on the grounds that
calling them `paid` while the transfer was blocked was a false statement. It invented a state --
`payable` with a non-NULL `payout_id` -- that `on_refund` has no branch for: the clawback branch
requires `payout_id IS NULL` and the adjustment branch requires `status='paid'`, so a refund
against a held payout withdrew nothing whatsoever. `run_payouts` now settles on attach regardless
of the hold, and this test is what holds that line.

No TRUNCATE of `users`, `sessions`, `login_attempts` or `audit_log`. Two files in this suite do
truncate those, and any later-sorting file that assumed a signed-in user already existed broke on
it. This file needs an admin only for `mark_paid`, and builds one per test.

Needs a database.
"""
import os
import secrets
from decimal import Decimal

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402
from growth_api.app import affiliates, auth, main, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

H = {"x-api-key": "k"}
_RUN = secrets.token_hex(4)
_seq = {"n": 0}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


@pytest.fixture(autouse=True)
def money_tables(schema):
    """A clean money slate, and nothing from the authentication tables.

    `commissions`, `payouts` and `affiliates` are the three this file reasons about, and
    `/payouts/run` is a whole-table operation -- it has no affiliate parameter -- so a stray
    payable commission from another file would be swept into a payout here and the `unsettled`
    report would name a creator this file never created. `contacts` and `drafts` come along
    because `run_payouts` writes the earnings email as a draft.
    """
    q("""TRUNCATE contacts, drafts, affiliates, clicks, attributions, payments, commissions,
         payouts, referral_codes, referral_rewards RESTART IDENTITY CASCADE""")


def _tag(label):
    _seq["n"] += 1
    return label + _RUN + str(_seq["n"])


def _creator(pan=True, method="UPI"):
    """A creator who can be paid, by default. Each hold test removes one thing."""
    tag = _tag("pe")
    return one("""INSERT INTO affiliates (name,email,code,token,status,kind,
                                          payout_method,pan_provided)
                  VALUES (%s,%s,%s,%s,'active','creator',%s,%s) RETURNING id""",
               ("Pay " + tag, tag + "@x.test", tag, "tok-" + tag, method, pan))["id"]


def _commission(affiliate_id, minor, currency="INR", inr=None, status="payable",
                payment_id=None, reason=None):
    """One commission row, written directly.

    Direct SQL rather than the webhook path on purpose. The point of three of these tests is that
    `amount_inr` and `amount_minor` can disagree for a non-INR currency, and the engine that
    writes commissions would never produce that disagreement -- only a settlement-currency change
    after the fact does, which is the scenario under test.
    """
    pid = payment_id or _tag("pay")
    major = Decimal(minor) / 100 if inr is None else Decimal(inr)
    return one("""INSERT INTO commissions (affiliate_id, payment_id, user_email, base_inr,
                                           rate_pct, amount_inr, amount_minor, base_minor,
                                           amount_currency, status, adjustment_reason)
                  VALUES (%s,%s,%s,%s,20,%s,%s,%s,%s,%s,%s) RETURNING id""",
               (affiliate_id, pid, pid + "@buyer.test", major * 5, major, minor,
                int(major * 500), currency, status, reason))["id"]


def _payment(payment_id, minor):
    """The payment row a refund needs.

    `amount_minor` is written as well as `amount_inr` because `payments_currency_mirror` only
    rejects on FALSE, so a NULL minor value makes it pass -- the same hole
    `017_payout_holds.sql` describes for `payouts`.
    """
    q("""INSERT INTO payments (payment_id, user_email, amount_inr, amount_minor, paid_at)
         VALUES (%s,%s,%s,%s,now())""",
      (payment_id, payment_id + "@buyer.test", Decimal(minor) / 100, minor))


def _run(period):
    return TestClient(main.app).post("/payouts/run?period=" + period, headers=H).json()


def _payout(affiliate_id):
    return one("SELECT * FROM payouts WHERE affiliate_id=%s", (affiliate_id,))


def _org_id():
    seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    if seed is None:
        auth.bootstrap_owner()
        seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    return seed["org_id"] if seed else 1


def _session(role="admin"):
    """A signed-in client and the user id behind it.

    The id is returned because R12.7 asks for the *acting* user on the payout row, and a test
    that only checked `paid_by IS NOT NULL` would pass against code that wrote the creator's id.
    """
    tag = secrets.token_hex(4)
    uid = one("INSERT INTO users (email,name,role,active,org_id)"
              " VALUES (%s,%s,%s,true,%s) RETURNING id",
              ("pe-" + tag + "@x.test", "Payout " + role, role, _org_id()))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), uid))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client, uid


# ---------------- minor-unit aggregation (R6.7) ----------------

def test_both_money_representations_are_written_on_every_payout():
    """R6.7: the NUMERIC columns and the minor-unit columns, in lockstep.

    Before 13.1 the insert named only `gross_inr`, `tds_inr` and `net_inr`, so every payout row
    carried NULL minor units. `payouts_currency_mirror` permitted that -- a CHECK rejects only on
    FALSE and a comparison against NULL is NULL -- and `affiliate_stats_minor` COALESCEd the NULL
    sum to zero, so a creator who had been paid read "Paid to you" as zero on their own portal.
    """
    creator = _creator()
    _commission(creator, 150000)   # 1,500.00 INR
    _run("2026-07")
    row = _payout(creator)
    assert (row["gross_minor"], row["tds_minor"], row["net_minor"]) == (150000, 0, 150000)
    assert Decimal(row["gross_inr"]) == Decimal("1500.00")
    assert Decimal(row["net_inr"]) == Decimal("1500.00")
    assert row["currency"].strip() == "INR"


def test_a_settlement_currency_payout_is_summed_over_minor_units(monkeypatch):
    """The discriminating case: `amount_inr` and `amount_minor` disagree, and minor units win.

    `gross_inr` holds a USD figure here, which reads oddly and is the schema's own compromise:
    `005` added the minor-unit columns alongside `002`'s `*_inr` names rather than renaming them,
    because every reader of the old names would have had to change at once. The `currency` column
    is what says which unit the row is in.
    """
    monkeypatch.setenv("PAYOUT_SETTLEMENT_CURRENCY", "USD")
    creator = _creator()
    _commission(creator, 500000, currency="USD", inr="1.00")   # $5,000.00, mislabelled 1.00
    _run("2026-07")
    row = _payout(creator)
    # Summing `amount_inr` gives 1.00, below AFF_MIN_PAYOUT_INR, and writes no row at all.
    assert row is not None, "the engine summed the NUMERIC column, not the minor units"
    assert row["gross_minor"] == 500000 and row["currency"].strip() == "USD"
    assert row["net_minor"] == 500000 and row["status"] == "to_pay"


def test_a_commission_outside_settlement_currency_is_neither_summed_nor_attached():
    """R6.7: one currency per payout, and the odd one out stays where it is.

    Attaching it would be the worse half of the old behaviour: the commission would read as
    settled by a payout whose gross never included it, so the money would be invisible in both
    places at once.
    """
    creator = _creator()
    _commission(creator, 60000)   # 600.00 INR
    _commission(creator, 60000)   # 600.00 INR
    stranded = _commission(creator, 900000, currency="USD", inr="9000.00")
    out = _run("2026-07")
    row = _payout(creator)
    assert row["gross_minor"] == 120000, "the USD commission was added to an INR total"
    assert row["currency"].strip() == "INR"
    left = one("SELECT status, payout_id FROM commissions WHERE id=%s", (stranded,))
    assert left == {"status": "payable", "payout_id": None}
    assert {"affiliate_id": creator, "currency": "USD", "commissions": 1,
            "total_minor": 900000} in out["unsettled"]


def test_a_settled_run_reports_nothing_unsettled():
    """The `unsettled` list existing at all is the signal, so it has to be empty normally."""
    creator = _creator()
    _commission(creator, 150000)
    assert _run("2026-07")["unsettled"] == []


# ---------------- TDS (R21.7) ----------------

def test_the_tds_year_to_date_counts_only_settlement_currency_payouts():
    """Section 194H is an INR obligation, and a USD payout is not INR money."""
    creator = _creator()
    one("""INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr,
                                gross_minor, tds_minor, net_minor, currency, status)
           VALUES (%s,'2026-04',50000,0,50000,5000000,0,5000000,'USD','paid') RETURNING id""",
        (creator,))
    _commission(creator, 150000)   # 1,500.00 INR
    _run("2026-07")
    row = one("SELECT * FROM payouts WHERE affiliate_id=%s AND period='2026-07'", (creator,))
    # Totalling `gross_inr` across currencies reads 51,500 and deducts 30.00.
    assert row["tds_minor"] == 0, "a USD payout counted toward the INR TDS threshold"
    assert row["net_minor"] == 150000


def test_the_tds_year_to_date_does_count_earlier_settlement_currency_payouts():
    """The other side of the same filter, so the currency predicate cannot be deleted for free."""
    creator = _creator()
    one("""INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr,
                                gross_minor, tds_minor, net_minor, currency, status)
           VALUES (%s,'2026-04',19000,0,19000,1900000,0,1900000,'INR','paid') RETURNING id""",
        (creator,))
    _commission(creator, 150000)   # 19,000 + 1,500 crosses TDS_THRESHOLD_INR of 20,000
    _run("2026-07")
    row = one("SELECT * FROM payouts WHERE affiliate_id=%s AND period='2026-07'", (creator,))
    assert row["tds_minor"] == 3000            # 2% of 1,500.00
    assert row["net_minor"] == 147000
    assert row["net_minor"] == row["gross_minor"] - row["tds_minor"]


@pytest.mark.parametrize("prior_minor, expected_tds_minor", [
    (0, 0),              # nowhere near the threshold
    (1850000, 0),        # 18,500 + 1,500 lands exactly on TDS_THRESHOLD_INR of 20,000
    (1850001, 3000),     # one paisa over, and the whole 2% applies to this gross
])
def test_tds_deducted_only_once_the_fy_threshold_is_crossed(prior_minor, expected_tds_minor):
    """R12.2, R12.3, R22.4: "crosses" is strict, and "at or below" means zero.

    The engine compares `fy_paid + gross > TDS_THRESHOLD`, so a year-to-date total landing exactly
    on 20,000 deducts nothing. That is R12.3 read literally -- "remains at or below
    `TDS_THRESHOLD_INR` ... SHALL record a TDS amount of zero" -- and the exact-boundary case is
    the one a `>=` typo would change silently, over-deducting from every creator who lands on the
    number. The middle row of this table is the only assertion in the suite that can fail on it.

    Note what the 2% applies to once the threshold is crossed: R12.2 deducts from "the current
    gross", not from the amount by which the year-to-date total exceeded the threshold. So one
    paisa over the line costs 30.00 on a 1,500.00 payout, not a fraction of a paisa.
    """
    creator = _creator()
    if prior_minor:
        one("""INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr,
                                    gross_minor, tds_minor, net_minor, currency, status)
               VALUES (%s,'2026-04',%s,0,%s,%s,0,%s,'INR','paid') RETURNING id""",
            (creator, Decimal(prior_minor) / 100, Decimal(prior_minor) / 100,
             prior_minor, prior_minor))
    _commission(creator, 150000)   # 1,500.00 this period
    _run("2026-07")
    row = one("SELECT * FROM payouts WHERE affiliate_id=%s AND period='2026-07'", (creator,))
    assert row["tds_minor"] == expected_tds_minor
    assert row["net_minor"] == 150000 - expected_tds_minor
    assert Decimal(row["tds_inr"]) == Decimal(expected_tds_minor) / 100


# ---------------- recording a settlement (R12.7, R12.8) ----------------

def test_recording_a_settlement_reference_records_the_reference_the_time_and_the_actor():
    """R12.7: three facts, not one.

    Transfers are made by hand, so `paid_by` is the only link between a payout row and the person
    who moved the money. Nothing in the suite asserted it before: `mark_paid` has written
    `current_user()["id"]` since it was first added, and a mutation replacing it with the
    creator's id, or with NULL, broke no test.
    """
    creator = _creator()
    _commission(creator, 150000)
    _run("2026-07")
    payout = _payout(creator)
    assert payout["paid_at"] is None and payout["paid_by"] is None and payout["reference"] is None

    client, actor = _session("admin")
    before = one("SELECT now() t")["t"]
    reference = "UTR-" + _RUN + "-settled"
    assert client.post("/admin/payouts/%d" % payout["id"], data={"reference": reference},
                       follow_redirects=False).status_code == 303

    after = _payout(creator)
    assert after["status"] == "paid"
    assert after["reference"] == reference
    assert after["paid_by"] == actor, "the acting user, not the creator"
    assert after["paid_at"] is not None and after["paid_at"] >= before


def test_a_settlement_reference_is_stored_stripped():
    """A UTR pasted from a bank statement arrives with whitespace, and it is matched by equality
    during reconciliation."""
    creator = _creator()
    _commission(creator, 150000)
    _run("2026-07")
    client, _actor = _session("admin")
    client.post("/admin/payouts/%d" % _payout(creator)["id"],
                data={"reference": "  UTR-" + _RUN + "  "}, follow_redirects=False)
    assert _payout(creator)["reference"] == "UTR-" + _RUN


@pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
def test_a_role_below_admin_cannot_record_a_settlement(role):
    """R12.8: a payout status change needs Role_Rank `admin` or above.

    Asserted on the row as well as the status code, because a handler that refused the redirect
    after writing would still have moved the money's record.
    """
    creator = _creator()
    _commission(creator, 150000)
    _run("2026-07")
    payout = _payout(creator)
    client, _uid = _session(role)
    assert client.post("/admin/payouts/%d" % payout["id"], data={"reference": "UTR-no"},
                       follow_redirects=False).status_code == 403
    after = _payout(creator)
    assert after["status"] == "to_pay" and after["reference"] is None and after["paid_by"] is None


def test_a_signed_out_request_cannot_record_a_settlement():
    creator = _creator()
    _commission(creator, 150000)
    _run("2026-07")
    payout = _payout(creator)
    assert TestClient(main.app).post("/admin/payouts/%d" % payout["id"],
                                     data={"reference": "UTR-no"},
                                     follow_redirects=False).status_code == 401
    assert _payout(creator)["reference"] is None


# ---------------- holds (R12.4, R21.7) ----------------

def test_a_creator_with_no_pan_indicator_gets_a_held_statement_not_a_skipped_one():
    """R12.4: the full statement is struck, and the transfer is what waits."""
    creator = _creator(pan=False, method="UPI")
    _commission(creator, 150000)
    out = _run("2026-07")
    row = _payout(creator)
    assert row["status"] == "held"
    assert "PAN" in row["hold_reason"] and "payout method" not in row["hold_reason"]
    # The statement is complete, which is the whole point of holding rather than skipping.
    assert (row["gross_minor"], row["tds_minor"], row["net_minor"]) == (150000, 0, 150000)
    assert out["payouts"][0]["status"] == "held"
    assert out["payouts"][0]["hold_reason"] == row["hold_reason"]


def test_a_creator_with_no_payout_method_gets_a_held_statement():
    creator = _creator(pan=True, method=None)
    _commission(creator, 150000)
    row = (_run("2026-07"), _payout(creator))[1]
    assert row["status"] == "held"
    assert "payout method" in row["hold_reason"] and "PAN" not in row["hold_reason"]


@pytest.mark.parametrize("method", [None, "", "   "])
def test_a_blank_payout_method_is_no_payout_method(method):
    """`002` documents the column as "'UPI' / 'bank'", and whitespace is neither."""
    creator = _creator(pan=True, method=method)
    _commission(creator, 150000)
    _run("2026-07")
    assert "payout method" in _payout(creator)["hold_reason"]


def test_both_gaps_are_reported_in_one_reason():
    """Telling an admin about one gap, waiting a run, then telling them about the other is two
    periods instead of one conversation."""
    creator = _creator(pan=False, method=None)
    _commission(creator, 150000)
    _run("2026-07")
    reason = _payout(creator)["hold_reason"]
    assert "PAN" in reason and "payout method" in reason


def test_a_creator_who_can_be_paid_is_not_held():
    creator = _creator(pan=True, method="bank")
    _commission(creator, 150000)
    _run("2026-07")
    row = _payout(creator)
    assert row["status"] == "to_pay" and row["hold_reason"] is None


def test_a_held_payout_still_settles_its_commissions():
    """`commissions.status='paid'` means "settled into a struck statement", not "money moved".

    It always has: the old engine set it while the payout was still `to_pay`. Leaving a held
    payout's commissions `payable` would invent a fourth state that `on_refund` has no branch
    for -- see the refund test below. The creator-facing total is unaffected either way, because
    `affiliate_stats.paid_out_inr` sums payouts `WHERE status='paid'`.
    """
    creator = _creator(pan=False, method=None)
    commission = _commission(creator, 150000)
    _run("2026-07")
    row = _payout(creator)
    settled = one("SELECT status, payout_id FROM commissions WHERE id=%s", (commission,))
    assert row["status"] == "held"
    assert settled == {"status": "paid", "payout_id": row["id"]}
    assert one("SELECT paid_out_minor FROM affiliate_stats_minor WHERE id=%s",
               (creator,))["paid_out_minor"] == 0


def test_marking_a_held_payout_paid_clears_its_reason():
    """An admin collects the PAN, sends the money, and does not wait for the next run.

    A reason left standing on a paid payout reads as an unresolved problem on the one surface an
    admin uses to find unresolved problems.
    """
    creator = _creator(pan=False, method=None)
    _commission(creator, 150000)
    _run("2026-07")
    payout = _payout(creator)
    client, _uid = _session("admin")
    response = client.post("/admin/payouts/%d" % payout["id"],
                           data={"reference": "UTR-" + _RUN}, follow_redirects=False)
    assert response.status_code == 303
    after = _payout(creator)
    assert after["status"] == "paid" and after["hold_reason"] is None
    assert after["reference"] == "UTR-" + _RUN
    # Now it counts as paid out, which is the transition the portal reads.
    assert one("SELECT paid_out_minor FROM affiliate_stats_minor WHERE id=%s",
               (creator,))["paid_out_minor"] == 150000


def test_an_amount_below_the_minimum_writes_no_row_at_all():
    """Not a held zero. A payout row is a statement, and a statement of an amount too small to
    transfer is one an admin has to dismiss every month."""
    creator = _creator()
    _commission(creator, 50000)   # 500.00, under AFF_MIN_PAYOUT_INR of 1,000
    out = _run("2026-07")
    assert _payout(creator) is None
    assert [p for p in out["payouts"] if p["affiliate_id"] == creator] == []


def test_a_creator_with_only_foreign_currency_commissions_writes_no_row():
    """The gross would be zero, which is the below-minimum case, and the `unsettled` report is
    where that creator shows up instead."""
    creator = _creator()
    _commission(creator, 900000, currency="USD", inr="9000.00")
    out = _run("2026-07")
    assert _payout(creator) is None
    assert [u for u in out["unsettled"] if u["affiliate_id"] == creator] == [
        {"affiliate_id": creator, "currency": "USD", "commissions": 1, "total_minor": 900000}]


# ---------------- refunds and duplicates ----------------

def test_a_refund_against_a_held_payout_still_claws_the_money_back():
    """R11.2, and the defect 13.1's first draft introduced.

    A refund has three branches in `on_refund`: an unseen payment defers, a live claim with no
    payout is clawed back, and a claim already inside a statement gets a negated `adjustment` row
    that nets off the next run. A held payout's commissions have to land in the third, and the
    first draft of 13.1 left them `payable` with a `payout_id` -- matching none of the three, so
    the refund withdrew nothing.
    """
    creator = _creator(pan=False, method=None)
    payment = _tag("heldpay")
    _commission(creator, 150000, payment_id=payment)
    _payment(payment, 150000)
    _run("2026-07")
    assert _payout(creator)["status"] == "held"

    affiliates.on_refund(payment)
    adjustment = one("""SELECT amount_minor, amount_inr, payout_id FROM commissions
                        WHERE payment_id=%s AND status='adjustment'""", (payment,))
    assert adjustment is not None, "a refund against a held payout withdrew nothing"
    assert adjustment["amount_minor"] == -150000
    assert Decimal(adjustment["amount_inr"]) == Decimal("-1500.00")
    assert adjustment["payout_id"] is None   # it belongs to the next run, not this statement
    # The paid row is the record of what the statement said and is never rewritten.
    assert one("SELECT count(*) n FROM commissions WHERE payment_id=%s AND status='paid'",
               (payment,))["n"] == 1


def test_an_adjustment_is_carried_into_the_next_period_and_nets_off():
    """R11.2: the contra entry reduces the following payout rather than restating this one."""
    creator = _creator()
    payment = _tag("refundpay")
    _commission(creator, 200000, payment_id=payment)   # 2,000.00
    _payment(payment, 200000)
    _run("2026-07")
    assert _payout(creator)["gross_minor"] == 200000
    affiliates.on_refund(payment)
    # The July statement is untouched: it is the record of what the creator was told.
    assert one("SELECT gross_minor FROM payouts WHERE affiliate_id=%s AND period='2026-07'",
               (creator,))["gross_minor"] == 200000
    _commission(creator, 400000)   # 4,000.00 earned in the next period
    _run("2026-08")
    later = one("SELECT * FROM payouts WHERE affiliate_id=%s AND period='2026-08'", (creator,))
    assert later["gross_minor"] == 200000   # 4,000 earned, less the 2,000 withdrawn
    assert Decimal(later["gross_inr"]) == Decimal("2000.00")


def test_re_running_the_same_period_changes_nothing():
    """`payouts_affiliate_id_period_key` is the backstop; the engine's own check is the manners.

    Workflow 10 is a schedule, and a schedule gets re-run by hand the moment anyone suspects it
    did not fire.
    """
    creator = _creator()
    _commission(creator, 150000)
    first = _run("2026-07")
    assert len(first["payouts"]) == 1
    second = _run("2026-07")
    assert second["payouts"] == []
    assert one("SELECT count(*) n FROM payouts WHERE affiliate_id=%s", (creator,))["n"] == 1


def test_a_second_run_does_not_re_attach_already_settled_commissions():
    creator = _creator()
    commission = _commission(creator, 150000)
    _run("2026-07")
    first = _payout(creator)["id"]
    _run("2026-08")
    assert one("SELECT payout_id FROM commissions WHERE id=%s",
               (commission,))["payout_id"] == first
    assert one("SELECT count(*) n FROM payouts WHERE affiliate_id=%s", (creator,))["n"] == 1


def test_two_creators_in_one_run_are_not_summed_together():
    """`GROUP BY affiliate_id` carries the money separation, so it is worth one assertion."""
    one_creator = _creator()
    other = _creator()
    _commission(one_creator, 150000)
    _commission(other, 250000)
    _run("2026-07")
    assert _payout(one_creator)["gross_minor"] == 150000
    assert _payout(other)["gross_minor"] == 250000
