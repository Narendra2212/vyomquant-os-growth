"""Example tests for the Event_Ingest payload contract (spec task 5.1).

Requirements 2.1-2.8, 3.1 and 3.6. The subject here is `ingest.py` alone: the route, the signature
check and the dispatch table arrive with task 5.2, and the property tests that generate over the
envelope arrive with tasks 5.5-5.10. What this file holds is the set of boundaries that example
tests state better than generators do -- the two *orderings*, which only show up when a payload
fails two ways at once and exactly one reason comes back.

`ingest()` touches no database, so everything except `TestDeadLetter` runs with no Postgres.
"""
import json

import pytest

from growth_api.app import ingest, migrate, money
from growth_api.app.db import q


def payload(**overrides):
    """A minimal accepted envelope, with `props` merged rather than replaced."""
    body = {"event_id": "e-1", "event": "signed_up", "email": "User@Example.com", "props": {}}
    props = overrides.pop("props", None)
    body.update(overrides)
    if props is not None:
        body["props"] = props
    return body


def paid(**props):
    """A complete `payment_succeeded` envelope (R2.3), with props overridable per test."""
    base = {
        "payment_id": "pay_QmX1k9ab",
        "amount_minor": 249900,
        "currency": "INR",
        "plan": "pro_monthly",
        "paid_at": "2026-11-02T09:14:21.900Z",
    }
    base.update(props)
    return payload(event="payment_succeeded", props=base)


def raw(body):
    return json.dumps(body, separators=(",", ":")).encode()


def sized(size):
    """An otherwise valid body padded to exactly `size` bytes."""
    body = payload(props={"pad": ""})
    body["props"]["pad"] = "x" * (size - len(raw(body)))
    return raw(body)


# ---------------------------------------------------------------------------------------------
# The vocabulary
# ---------------------------------------------------------------------------------------------

def test_the_vocabulary_is_the_five_existing_names_and_the_seven_new_ones():
    """R2.1 and R2.2. Spelled out rather than counted: a typo in a name is the defect."""
    assert ingest.EVENT_NAMES == frozenset({
        "signed_up", "backtest_run", "paper_deployed", "subscribed", "cancelled",
        "payment_succeeded", "refunded", "trial_started", "trial_ended",
        "referral_linked", "plan_changed", "last_active",
    })


def test_every_required_field_has_a_reason_naming_it():
    """R3.6. The dead-letter row has to name the missing field, so the two tables agree."""
    for event, fields in ingest.REQUIRED_PROPS.items():
        for field in fields:
            assert ingest.Reason("missing_" + field).value == "missing_" + field, event


# ---------------------------------------------------------------------------------------------
# Ordering boundary 1: size precedes parsing
# ---------------------------------------------------------------------------------------------

def test_a_body_that_is_both_oversized_and_malformed_is_rejected_for_its_size():
    """The oversized body never costs a JSON parse, so its malformedness is never discovered."""
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(b"{" * (ingest.MAX_BODY + 1))
    assert (caught.value.status, caught.value.reason) == (413, ingest.Reason.TOO_LARGE)


def test_a_body_of_exactly_the_bound_is_parsed():
    """R1.4 promises to accept a payload *of at most* 64 KiB, so the rejection is strictly over."""
    assert len(sized(ingest.MAX_BODY)) == ingest.MAX_BODY
    assert ingest.ingest(sized(ingest.MAX_BODY)).event == "signed_up"
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(sized(ingest.MAX_BODY) + b" ")
    assert caught.value.reason is ingest.Reason.TOO_LARGE


def test_a_body_within_the_bound_that_is_not_json_is_a_422():
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(b"{not json")
    assert (caught.value.status, caught.value.reason) == (422, ingest.Reason.MALFORMED_JSON)


# ---------------------------------------------------------------------------------------------
# Ordering boundary 2: currency precedes the per-event fields
# ---------------------------------------------------------------------------------------------

def test_an_unknown_currency_beats_a_missing_required_field():
    """R2.8 gets its own reason rather than whichever field happened to be checked first."""
    body = paid(currency="ZZZ")
    del body["props"]["plan"]
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(body))
    assert (caught.value.status, caught.value.reason) == (422, ingest.Reason.BAD_CURRENCY)


def test_a_three_letter_non_currency_is_refused_by_the_table_not_by_its_shape():
    """"ZZZ" is three uppercase letters and not a currency, so membership is the test (R2.8)."""
    assert "ZZZ" not in money.EXPONENTS
    for code in ("ZZZ", "inr", " INR", "INR ", "US", "USDD", 826, None):
        with pytest.raises(ingest.Rejected) as caught:
            ingest.ingest(raw(paid(currency=code)))
        assert caught.value.reason is ingest.Reason.BAD_CURRENCY, code


def test_an_absent_currency_is_refused_only_where_an_amount_is_required():
    """Both halves of R2.8. `signed_up` carries no amount, so it carries no currency either."""
    body = paid()
    del body["props"]["currency"]
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(body))
    assert caught.value.reason is ingest.Reason.BAD_CURRENCY
    assert ingest.ingest(raw(payload())).event == "signed_up"


# ---------------------------------------------------------------------------------------------
# Per-event required fields
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["payment_id", "amount_minor", "plan", "paid_at"])
def test_payment_succeeded_422s_on_each_required_field_independently(field):
    """R2.3: each of the four is required on its own, not three-of-four."""
    body = paid()
    del body["props"][field]
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(body))
    expected = "missing_amount" if field == "amount_minor" else "missing_" + field
    assert (caught.value.status, caught.value.reason.value) == (422, expected)


def test_a_complete_payment_succeeded_is_accepted_with_its_money_amount():
    accepted = ingest.ingest(raw(paid()))
    assert accepted.event == "payment_succeeded"
    assert ingest.money_of(accepted.props) == money.Money(249900, "INR")


@pytest.mark.parametrize("field,value", [
    ("payment_id", ""),
    ("payment_id", None),
    ("plan", "   "),
    ("amount_minor", 2499.0),
    ("amount_minor", "249900"),
    ("amount_minor", True),
    ("paid_at", "whenever"),
])
def test_a_present_but_unusable_required_field_is_as_missing_as_an_absent_one(field, value):
    """The reason an admin reads is the same, because the operational fact is the same."""
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(paid(**{field: value})))
    assert caught.value.status == 422
    assert caught.value.reason.value.startswith("missing_")


@pytest.mark.parametrize("field", ["payment_id", "refunded_at"])
def test_refunded_requires_the_payment_identifier_and_a_refund_timestamp(field):
    """R2.4."""
    props = {"payment_id": "pay_QmX1k9ab", "refunded_at": "2026-12-01T00:00:00Z"}
    assert ingest.ingest(raw(payload(event="refunded", props=props))).event == "refunded"
    del props[field]
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(payload(event="refunded", props=props)))
    assert caught.value.reason.value == "missing_" + field


# ---------------------------------------------------------------------------------------------
# Shape, normalisation and round-tripping
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("field,reason", [
    ("event", "missing_event"),
    ("email", "missing_email"),
    ("event_id", "missing_event_id"),
])
def test_the_three_envelope_fields_are_required(field, reason):
    """R3.1 for `event_id`. Absent, blank and wrong-typed are all the same answer."""
    for unusable in ("", "   ", None, []):
        body = payload()
        body[field] = unusable
        with pytest.raises(ingest.Rejected) as caught:
            ingest.ingest(raw(body))
        assert (caught.value.status, caught.value.reason.value) == (422, reason)
    body = payload()
    del body[field]
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(body))
    assert caught.value.reason.value == reason


def test_props_that_is_not_an_object_is_a_malformed_envelope():
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(payload(props="pay_1")))
    assert caught.value.reason is ingest.Reason.MALFORMED_JSON


def test_an_absent_props_is_an_empty_one():
    body = payload()
    del body["props"]
    assert ingest.ingest(raw(body)).props == {}


def test_the_email_is_lower_cased_and_every_supplied_prop_survives():
    """R2.5: each supplied value is recorded, so `ingest` adds and removes nothing."""
    props = {"ref_code": "CRE8", "referrer_account_id": "acc_9", "attributed_at": "2026-01-01Z",
             "unknown_to_growth_os": [1, {"deep": True}]}
    accepted = ingest.ingest(raw(payload(props=dict(props))))
    assert accepted.email == "user@example.com"
    assert accepted.props == props


def test_a_parsed_payload_may_be_supplied_instead_of_being_re_parsed():
    """The Backfill path holds the object already; the HTTP route passes bytes alone."""
    body = paid()
    assert ingest.ingest(raw(body), body).event_id == "e-1"


def test_the_source_timestamp_is_read_but_never_required():
    """R5.6 loses one observation; a real event is not dropped over a timestamp format."""
    assert ingest.ingest(raw(payload(source_ts="2026-11-02T09:14:22.481Z"))).source_ts is not None
    assert ingest.ingest(raw(payload(source_ts="2026-11-02T09:14:22.481481481Z"))).source_ts
    assert ingest.ingest(raw(payload(source_ts="lunchtime"))).source_ts is None
    assert ingest.ingest(raw(payload())).source_ts is None


def test_an_accepted_payload_is_never_a_duplicate_until_the_insert_says_so():
    """`ingest` runs no query, so it cannot know. The caller's insert fills this in."""
    assert ingest.ingest(raw(payload())).duplicate is False


# ---------------------------------------------------------------------------------------------
# Unknown names are parked, not rejected (R2.7)
# ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "churned",                 # a name SaaS_Platform might add tomorrow
    "Signed_Up",               # near-miss: case
    "signed_up.",              # near-miss: trailing dot
    "signed",                  # near-miss: a prefix of a recognised name
    " churned ",               # surrounding space, which is stripped rather than recorded
])
def test_an_unknown_event_name_is_accepted_and_parked(name):
    """R2.7. Accepted and recorded; the caller answers 202 and dispatches nothing.

    No required-field check applies, because an unknown name has no documented fields to require --
    which is why none of these payloads carries props at all.
    """
    accepted = ingest.ingest(raw(payload(event=name)))
    assert accepted.event == name.strip()
    assert accepted.event not in ingest.EVENT_NAMES


def test_an_unknown_name_needs_no_props_at_all():
    accepted = ingest.ingest(raw(payload(event="churned")))
    assert accepted.props == {} and accepted.event not in ingest.EVENT_NAMES


# ---------------------------------------------------------------------------------------------
# Event_Id verification (R3.1)
# ---------------------------------------------------------------------------------------------

FACTS = {"schema": "public", "table": "payments", "pk": 41, "op": "INSERT",
         "changed_at": "2026-11-02 09:14:22.481+00"}


def derived():
    return ingest.derive_event_id(*[FACTS[name] for name in ingest.SOURCE_FACTS])


def test_the_digest_is_a_sha256_over_the_colon_joined_source_facts():
    import hashlib
    joined = "public:payments:41:INSERT:2026-11-02 09:14:22.481+00"
    assert derived() == hashlib.sha256(joined.encode()).hexdigest()


def test_a_null_fact_is_skipped_rather_than_joined_as_a_blank():
    """PostgreSQL `concat_ws` skips NULLs, so the Python twin must not leave an empty slot."""
    import hashlib
    expected = hashlib.sha256(b"public:payments:INSERT").hexdigest()
    assert ingest.derive_event_id("public", "payments", None, "INSERT", None) == expected


def test_a_matching_digest_leaves_the_flag_clear():
    body = paid(_src=dict(FACTS))
    body["event_id"] = derived()
    assert ingest.ingest(raw(body)).id_mismatch is False


def test_a_digest_mismatch_is_accepted_with_the_flag_set_and_never_rejected():
    """A drifted id cannot double-pay -- the unique index and `uq_commissions_live_payment` hold
    the money invariant -- so rejecting would discard a real payment over a formatting difference."""
    body = paid(_src=dict(FACTS))
    body["event_id"] = "0" * 64
    accepted = ingest.ingest(raw(body))
    assert (accepted.id_mismatch, accepted.event_id) == (True, "0" * 64)


@pytest.mark.parametrize("facts", [None, {}, {"schema": "public"}, "public:payments", 7])
def test_an_unverifiable_payload_is_not_a_mismatch(facts):
    """Absent or partial facts mean "nothing to compare", which is not "verified equal" and is
    certainly not a mismatch: a digest over some of the facts would flag every row."""
    body = paid() if facts is None else paid(_src=facts)
    assert ingest.ingest(raw(body)).id_mismatch is False


# ---------------------------------------------------------------------------------------------
# The rejection carries no payload text
# ---------------------------------------------------------------------------------------------

def test_a_rejection_message_is_the_reason_and_nothing_else():
    """The 422 body is built from this, so it must not be able to echo the payload back."""
    with pytest.raises(ingest.Rejected) as caught:
        ingest.ingest(raw(paid(currency="s3cr3t-looking-value")))
    assert str(caught.value) == "bad_currency"


# ---------------------------------------------------------------------------------------------
# The dead-letter store (R3.6) -- the one part of this module that writes
# ---------------------------------------------------------------------------------------------

@pytest.fixture(scope="class")
def migrated():
    """One application is enough to have `ingest_dead_letters` to write to."""
    migrate.run()


@pytest.mark.usefixtures("migrated")
class TestDeadLetter:
    def rows(self, reason):
        return q("SELECT * FROM ingest_dead_letters WHERE reason=%s", (reason,))

    def test_a_rejected_payload_is_recorded_with_its_reason_and_name(self):
        reason = ingest.Reason.MISSING_PLAN
        before = len(self.rows(reason.value))
        ingest.dead_letter(raw(paid()), reason)
        after = self.rows(reason.value)
        assert len(after) == before + 1
        assert after[-1]["event_name"] == "payment_succeeded"
        assert json.loads(after[-1]["body"])["props"]["plan"] == "pro_monthly"

    def test_the_reason_is_stored_as_its_value_not_as_its_repr(self):
        """`str()` on a (str, Enum) member renders `Reason.TOO_LARGE`, and a person reads this."""
        ingest.dead_letter(b"{" * 10, ingest.Reason.MALFORMED_JSON)
        assert self.rows("malformed_json"), "nothing stored under the reason's value"
        assert not self.rows("Reason.MALFORMED_JSON")

    def test_a_body_that_is_not_text_is_still_recorded(self):
        """A NUL byte is rejected by a TEXT column, and losing the record is worse than mangling
        one byte of it. An oversized body is truncated to the bound."""
        ingest.dead_letter(b"\x00\xff" + b"x" * ingest.MAX_BODY, ingest.Reason.TOO_LARGE)
        row = self.rows("too_large")[-1]
        assert row["event_name"] is None
        assert "\x00" not in row["body"]
        assert len(row["body"]) <= ingest.MAX_BODY
