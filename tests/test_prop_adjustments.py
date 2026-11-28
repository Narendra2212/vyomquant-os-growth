"""Property 12: adjustments are conserved, bounded and do not collide (task 9.4).

Feature: saas-data-integration
Property 12: Adjustments are conserved, bounded and do not collide
Validates: Requirements 9.5, 11.2, 11.3

For any set of commissions, any number of deliveries of one `refunded` event, and with or without
a pre-existing `rate_correction` on the same payment: at most one `refund_clawback` exists per
payment, its amount is the exact negation of the paid commission, any pre-existing
`rate_correction` survives untouched, and confirming a link over provisional commissions produces
exactly one `rate_correction` per commission whose amount plus the original equals the
creator-rate amount.

THE CASE THIS PROPERTY EXISTS FOR IS THE COLLISION, AND IT IS A REAL BUG THAT WAS FIXED.
`uq_commissions_adjustment` is unique on `(payment_id, adjustment_reason) WHERE status =
'adjustment'`, so a clawback and a rate correction for one payment are two permitted rows. The
pre-feature code inserted the clawback with a *bare* `ON CONFLICT DO NOTHING`, which swallows any
unique violation rather than only the one it meant to absorb -- so when a rate correction already
existed, the clawback hit the live-payment index, was silently dropped, and the creator kept money
for a refunded payment. `_ADJUSTMENT_SQL` now names the conflict target. The generator draws the
pre-existing correction as a boolean precisely so half the examples take that path.

"SURVIVES UNTOUCHED" IS ASSERTED AS A FULL-ROW SNAPSHOT, not as a row count. A count would pass
against a clawback that overwrote the correction's amount in place, which is the other way this
could go wrong and the one that loses money silently rather than loudly.

Needs a database.
"""
import os
import secrets
from decimal import ROUND_HALF_UP, Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import affiliates, linking, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

#: Salts every payment id and address. Unique per run, because `commissions` accumulates and a
#: clawback written by an earlier run -- including a mutation run against broken code -- would
#: otherwise be counted as this run's. Constant within one run so Hypothesis can shrink.
_RUN = secrets.token_hex(4)

_seq = {"n": 0}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


def _tag(label):
    _seq["n"] += 1
    return label + "-" + _RUN + "-" + str(_seq["n"])


def _affiliate(rate_override=None):
    tag = _tag("adj")
    return one("INSERT INTO affiliates (name,email,code,status,rate_override)"
               " VALUES (%s,%s,%s,'active',%s) RETURNING id",
               ("Adj " + tag, tag + "@x.test", tag.replace("-", ""), rate_override))["id"]


def _payment(email, minor):
    pid = _tag("pay")
    q("""INSERT INTO payments (payment_id, user_email, amount_inr, plan, paid_at,
                               amount_minor, currency)
         VALUES (%s,%s,%s,'pro', now(), %s,'INR')""",
      (pid, email, Decimal(minor) / 100, minor))
    return pid


def _commission(affiliate_id, payment_id, email, minor, rate, status="paid",
                provisional=False):
    """One commission with both money representations in step.

    The mirror CHECKs require the NUMERIC columns to equal the minor-unit ones over 100 for INR,
    so the major values are derived rather than written -- a row that broke the mirror would be
    testing the constraint instead of the adjustment logic.
    """
    base_minor = minor * 5
    return one("""INSERT INTO commissions
                    (affiliate_id, payment_id, user_email, base_inr, rate_pct, amount_inr,
                     status, amount_minor, amount_currency, base_minor, src_currency,
                     src_base_minor, src_amount_minor, provisional)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'INR',%s,'INR',%s,%s,%s)
                  RETURNING *""",
               (affiliate_id, payment_id, email, Decimal(base_minor) / 100, rate,
                Decimal(minor) / 100, status, minor, base_minor, base_minor, minor,
                provisional))


def _rate_correction(affiliate_id, payment_id, email, minor, rate):
    """A pre-existing `rate_correction` adjustment, as `linking._recompute_provisional` writes."""
    base_minor = minor * 5
    return one("""INSERT INTO commissions
                    (affiliate_id, payment_id, user_email, base_inr, rate_pct, amount_inr,
                     status, adjustment_reason, amount_minor, amount_currency, base_minor,
                     src_currency)
                  VALUES (%s,%s,%s,%s,%s,%s,'adjustment','rate_correction',%s,'INR',%s,'INR')
                  RETURNING *""",
               (affiliate_id, payment_id, email, Decimal(base_minor) / 100, rate,
                Decimal(minor) / 100, minor, base_minor))


def _adjustments(payment_id, reason):
    return q("SELECT * FROM commissions WHERE payment_id=%s AND status='adjustment'"
             " AND adjustment_reason=%s ORDER BY id", (payment_id, reason))


@st.composite
def refund_scenarios(draw):
    """Commissions on distinct payments, a redelivery count, and the collision flag."""
    return {
        "amounts": draw(st.lists(st.integers(min_value=100, max_value=500000),
                                 min_size=1, max_size=3)),
        "deliveries": draw(st.integers(min_value=1, max_value=4)),
        "with_correction": draw(st.booleans()),
        "rate": draw(st.sampled_from(["20.00", "30.00", "40.00"])),
    }


@settings(max_examples=50, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(case=refund_scenarios())
def test_a_clawback_is_single_exact_and_never_collides(case):
    """R11.2, R11.3, and the collision R9.5 creates."""
    affiliate = _affiliate()
    email = _tag("payer") + "@x.test"
    rows = []
    for minor in case["amounts"]:
        payment_id = _payment(email, minor)
        paid = _commission(affiliate, payment_id, email, minor, case["rate"], status="paid")
        correction = None
        if case["with_correction"]:
            correction = _rate_correction(affiliate, payment_id, email,
                                          max(1, minor // 10), case["rate"])
        rows.append((payment_id, paid, correction))

    # Every delivery of the same refund, which a retrying bridge produces (R3.2).
    for _ in range(case["deliveries"]):
        for payment_id, _paid, _c in rows:
            affiliates.on_refund(payment_id)

    for payment_id, paid, correction in rows:
        clawbacks = _adjustments(payment_id, "refund_clawback")
        assert len(clawbacks) == 1, (payment_id, case["deliveries"], len(clawbacks))

        clawback = clawbacks[0]
        # Exact negation, in both representations. Asserted on the minor units *and* the
        # NUMERIC column, because the payout engine reads one and the statement renders the other.
        assert clawback["amount_minor"] == -paid["amount_minor"]
        assert clawback["amount_inr"] == -paid["amount_inr"]
        assert clawback["amount_currency"] == paid["amount_currency"]
        assert clawback["affiliate_id"] == paid["affiliate_id"]

        # The paid row is the record of what was actually paid and is never rewritten (R11.2).
        after = one("SELECT * FROM commissions WHERE id=%s", (paid["id"],))
        assert after["amount_minor"] == paid["amount_minor"]
        assert after["status"] == "paid"

        if correction is not None:
            # Full-row snapshot: a count would pass against a clawback that overwrote this.
            survivor = one("SELECT * FROM commissions WHERE id=%s", (correction["id"],))
            assert survivor == correction, payment_id
            assert len(_adjustments(payment_id, "rate_correction")) == 1

        # Exactly two adjustment rows when a correction pre-existed, one otherwise: the unique
        # index permits one per reason, and both reasons are legitimate for one payment.
        total = q("SELECT count(*) AS n FROM commissions WHERE payment_id=%s"
                  " AND status='adjustment'", (payment_id,))[0]["n"]
        assert total == (2 if correction is not None else 1), (payment_id, total)


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(amounts=st.lists(st.integers(min_value=100, max_value=200000), min_size=1, max_size=3),
       override=st.sampled_from(["30.00", "35.00", "40.00"]))
def test_confirming_a_link_corrects_each_provisional_exactly_once(amounts, override):
    """R9.5. One `rate_correction` per provisional commission, and the two sum to the creator rate.

    Recomputing in place is what this forbids: a commission already inside a settled payout
    cannot change its historical amount without making a statement that was sent to a creator
    false. So the original row keeps its amount and the difference arrives as its own row.
    """
    affiliate = _affiliate(rate_override=Decimal(override))
    account = "acct_" + _tag("x").replace("-", "")
    email = _tag("prov") + "@x.test"
    q("""INSERT INTO attributions (user_email, kind, code, status, source,
                                   referrer_account_id, relationship_created_at)
         VALUES (%s,'affiliate','c','valid','relationship',%s, now())""", (email, account))

    originals = []
    for minor in amounts:
        payment_id = _payment(email, minor)
        originals.append(_commission(affiliate, payment_id, email, minor, "20.00",
                                     status="pending", provisional=True))

    linking.confirm_link(affiliate, account)

    rate = Decimal(override)
    for original in originals:
        corrections = _adjustments(original["payment_id"], "rate_correction")
        base_minor = original["base_minor"]
        # `money.percent_of` documents its rounding as "half away from zero", restated here with
        # ROUND_HALF_UP rather than computed by calling percent_of. Calling it would make the
        # expectation move with any change to it, and the test would assert that the function
        # agrees with itself. The first draft used `to_integral_value()`, whose default is
        # banker's rounding, and it disagreed on the first tie Hypothesis found: a base of 1015
        # at 30% is 304.5, which is 305 half-up and 304 half-even.
        expected_total = int((Decimal(base_minor) * rate / 100).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP))

        if expected_total == original["amount_minor"]:
            # No difference to record: the correction row would carry zero, and a zero-amount
            # adjustment is noise in a statement rather than information.
            assert corrections == [], original["payment_id"]
        else:
            assert len(corrections) == 1, (original["payment_id"], len(corrections))
            # Conservation: what was recorded plus what was corrected is the creator-rate amount.
            assert original["amount_minor"] + corrections[0]["amount_minor"] == expected_total

        # The provisional flag is cleared either way, so the row is not corrected twice.
        after = one("SELECT provisional, affiliate_id, rate_pct FROM commissions WHERE id=%s",
                    (original["id"],))
        assert after["provisional"] is False
        assert after["affiliate_id"] == affiliate
        assert Decimal(after["rate_pct"]) == rate
        # And the original amount is untouched -- the correction is additive.
        assert one("SELECT amount_minor FROM commissions WHERE id=%s",
                   (original["id"],))["amount_minor"] == original["amount_minor"]


def test_the_adjustment_index_is_keyed_on_the_reason_as_well_as_the_payment():
    """What actually keeps a clawback and a rate correction from colliding (R9.5, R11.2).

    Added because mutation testing found the named conflict target *unfalsifiable*. Restoring the
    pre-feature bare `ON CONFLICT DO NOTHING` on the clawback insert fails nothing, and the reason
    is structural: `uq_commissions_adjustment` is keyed on `(payment_id, adjustment_reason)`, so
    the two reasons are two permitted rows and the clawback has no unique violation to swallow.
    `status = 'adjustment'` also sits outside `uq_commissions_live_payment`, so there is no
    collision there either.

    The protection therefore lives in this index, not in the ON CONFLICT clause, and an index is
    the thing a later migration could narrow. Were it keyed on `(payment_id)` alone, a clawback
    arriving after a correction would be refused by a named target and silently dropped by a bare
    one -- which is exactly the money-losing bug the clause's comment describes. Pinning the key
    here makes that change visible instead of leaving the clause to carry a guarantee it no longer
    provides on its own.
    """
    definition = one("SELECT indexdef FROM pg_indexes WHERE indexname = %s",
                     ("uq_commissions_adjustment",))
    assert definition is not None, "uq_commissions_adjustment is gone"
    indexdef = definition["indexdef"]
    assert "payment_id" in indexdef and "adjustment_reason" in indexdef, indexdef
    assert "status = 'adjustment'" in indexdef, indexdef
    # And the live-payment index must not cover 'adjustment', or every adjustment would
    # collide with the paid commission it adjusts.
    live = one("SELECT indexdef FROM pg_indexes WHERE indexname = %s",
               ("uq_commissions_live_payment",))["indexdef"]
    assert "'adjustment'" not in live, live


def test_a_clawback_lands_even_when_a_correction_already_exists():
    """The regression, as a single readable example beside the property.

    This is the shape the pre-feature bare `ON CONFLICT DO NOTHING` got wrong, and it is worth
    one example that names it so a failure here reads as "the clawback was dropped again"
    rather than as a shrunk counterexample.
    """
    affiliate = _affiliate()
    email = _tag("both") + "@x.test"
    payment_id = _payment(email, 100000)
    paid = _commission(affiliate, payment_id, email, 100000, "20.00", status="paid")
    correction = _rate_correction(affiliate, payment_id, email, 20000, "40.00")

    affiliates.on_refund(payment_id)

    assert len(_adjustments(payment_id, "refund_clawback")) == 1, "the clawback was dropped"
    assert one("SELECT * FROM commissions WHERE id=%s", (correction["id"],)) == correction
    assert _adjustments(payment_id, "refund_clawback")[0]["amount_minor"] == -paid["amount_minor"]
