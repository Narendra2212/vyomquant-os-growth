"""Property 3: an unrecognised currency code is refused everywhere it is read.

Feature: saas-data-integration
Property 3: An unrecognised currency code is refused everywhere it is read
Validates: Requirements 2.8, 6.3

"Everywhere" is two readers, and the property is that they agree exactly. `money.parse_currency`
says so in its own docstring -- repairing "inr" or " INR " there would make it admit strings the
ingest path refuses -- so this asserts the biconditional rather than checking each side against
a list. A one-sided test would pass against a reader that refused everything, and two separate
one-sided tests would pass even while the two sets quietly diverged.

The candidates are chosen so the interesting disagreements are reachable: case and whitespace
near-misses, which neither reader repairs; `XXX` and `XAU`, which are real ISO 4217 codes that
`money.EXPONENTS` leaves out because an amount in them has no minor unit; `ZZZ`, three uppercase
letters that are not a currency; and non-strings, which only one reader has an obvious answer
for.

`ingest.ingest` is called directly rather than over HTTP. It is the reader, it needs no database,
and the payload is built so that a bad currency is the only rejection it can earn -- every other
required field is present and usable, so a `bad_currency` reason is evidence about the currency
and not about the envelope.

The database CHECK is a third place a currency is written, and it is deliberately **not** part of
the biconditional: `base ~ ^[A-Z]{3}$` enforces shape and not membership, so it admits `ZZZ`
while both readers refuse it. That asymmetry is asserted rather than glossed over, because it is
what makes the two readers the real gate.

No database needed for the property; one example touches a table to show the CHECK is shape-only.
"""
import json
import os

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import ingest, money  # noqa: E402

from saas_strategies import (  # noqa: E402
    NEAR_MISS_CURRENCIES, currency_codes, unknown_currency_codes,
)

#: Everything worth asking both readers about. The explicit list carries the cases a generator
#: would reach rarely or never, and is kept beside the generated ones rather than instead of
#: them.
NAMED = ["INR", "inr", "Inr", " INR", "INR ", " INR ", "IN", "INRR", "I NR",
         "XXX", "XAU", "ZZZ", "AAA", "", "  ", "\tUSD\n"]

CANDIDATES = st.one_of(
    currency_codes(),
    unknown_currency_codes(),
    st.sampled_from(sorted(NEAR_MISS_CURRENCIES)),
    st.sampled_from(NAMED),
    st.text(alphabet="abcABCXZ ", min_size=0, max_size=5),
    st.sampled_from([None, 7, True, 3.5]),
)


def _money_refuses(code) -> bool:
    """Whether `money.parse_currency` refuses this code."""
    try:
        money.parse_currency(code)
    except money.BadCurrency:
        return True
    return False


def _ingest_refuses(code) -> bool:
    """Whether Event_Ingest refuses a payment for carrying this currency.

    Every other required field is present and usable, so the only rejection this payload can
    earn is about the currency. A rejection for any other reason is a bug in this helper rather
    than a disagreement between the readers, so it is raised rather than counted.
    """
    body = {
        "event": "payment_succeeded",
        "email": "buyer@example.test",
        "event_id": "cur-probe",
        "props": {
            "payment_id": "pay_currency_probe",
            "amount_minor": 100000,
            "currency": code,
            "plan": "pro",
            "paid_at": "2031-03-07T09:14:22Z",
        },
    }
    try:
        ingest.ingest(json.dumps(body).encode())
    except ingest.Rejected as exc:
        if exc.reason is ingest.Reason.BAD_CURRENCY:
            return True
        raise AssertionError(
            "the probe payload earned an unrelated rejection: " + exc.reason.value) from None
    return False


@settings(max_examples=250, deadline=None)
@given(code=CANDIDATES)
def test_both_readers_refuse_exactly_the_same_currency_codes(code):
    """Property 3 (R2.8, R6.3). The biconditional, which is the whole claim."""
    assert _ingest_refuses(code) == _money_refuses(code), code


@settings(max_examples=120, deadline=None)
@given(code=unknown_currency_codes())
def test_an_unrecognised_code_is_refused_by_both(code):
    """The positive direction, stated on its own so a failure says which side let it through.

    Guards against the biconditional holding vacuously: if both readers started accepting
    everything the test above would still pass, and this one would not."""
    assert _money_refuses(code), code
    assert _ingest_refuses(code), code


@settings(max_examples=120, deadline=None)
@given(code=currency_codes())
def test_a_recognised_code_is_accepted_by_both(code):
    """The other direction, and the false-negative guard: a reader that refused every code
    would satisfy the two tests above and fail this one."""
    assert not _money_refuses(code), code
    assert not _ingest_refuses(code), code


def test_an_absent_currency_is_bad_currency_not_a_missing_amount():
    """R2.8 names an absent code and an unrecognised one in the same breath, and the reason
    vocabulary follows: a minor-unit count with no currency is not an amount, so the pair fails
    as a pair rather than as a missing `amount`."""
    body = {"event": "payment_succeeded", "email": "a@b.co", "event_id": "cur-absent",
            "props": {"payment_id": "p1", "amount_minor": 1000, "plan": "pro",
                      "paid_at": "2031-03-07T09:14:22Z"}}
    with pytest.raises(ingest.Rejected) as exc:
        ingest.ingest(json.dumps(body).encode())
    assert exc.value.reason is ingest.Reason.BAD_CURRENCY
    assert exc.value.status == 422


def test_the_database_check_enforces_shape_and_not_membership():
    """The third place a currency is written, and why it is not part of the biconditional.

    `payments_currency_check` is `currency ~ '^[A-Z]{3}$'`, so it admits `ZZZ` -- three
    uppercase letters that are not a currency -- while both readers refuse it. The constraint is
    a backstop against a malformed string reaching a column, not a substitute for the readers.
    Asserting it this way round means a later reading of "the database validates currencies"
    has a test that contradicts it.
    """
    import secrets

    import psycopg

    from growth_api.app import migrate
    from growth_api.app.db import q

    migrate.run()
    assert _money_refuses("ZZZ") and _ingest_refuses("ZZZ")

    tag = "cur-" + secrets.token_hex(4)
    q("INSERT INTO payments (payment_id, user_email, amount_inr, currency)"
      " VALUES (%s,%s,%s,%s)", (tag, "a@b.co", "100.00", "ZZZ"))
    assert q("SELECT currency FROM payments WHERE payment_id=%s", (tag,))[0]["currency"] == "ZZZ"

    with pytest.raises(psycopg.Error):
        q("INSERT INTO payments (payment_id, user_email, amount_inr, currency)"
          " VALUES (%s,%s,%s,%s)", (tag + "-lower", "a@b.co", "100.00", "zzz"))

    q("DELETE FROM payments WHERE payment_id=%s", (tag,))
