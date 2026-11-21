"""Property 2: a rejected payload is recorded once, and nothing downstream happens.

Feature: saas-data-integration
Property 2: A rejected payload is recorded once, and nothing downstream happens
Validates: Requirements 2.3, 2.4, 3.6

Three claims, and the third is the one a weaker test would skip.

**Once.** Exactly one dead-letter row per rejected delivery -- not zero, which would lose the
record R3.6 promises an admin, and not two, which is what a rejection path that both writes and
re-raises into another writer produces. `ingest()` writes none by contract and the route is the
only caller, so "once" is a property of there being one writer; this asserts it from outside.

**The reason names a field that was actually damaged.** The strategy deliberately does not
encode which of several damaged fields the contract reports first, so the assertion is
membership rather than equality. A test that pinned one field would be asserting the check
order, which is not what R2.3 or R2.4 say.

**Nothing downstream.** No Event_Store row, and no payment or commission either. A rejection
that still recorded the event would make the duplicate index the only thing standing between a
malformed payload and a commission.

The error body is also checked for silence: `Rejected` carries no free-form text, so a 422 must
not echo a byte of the payload back to the sender. The nonce makes that assertable -- it is in
the body that was sent and must not be in the answer that comes back.

Needs a database.
"""
import hashlib
import hmac
import json
import os
import secrets

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import main, migrate  # noqa: E402
from growth_api.app.db import one  # noqa: E402

from saas_strategies import damaged_payload  # noqa: E402

#: Salts every nonce. Unique per run rather than per process, because a dead-letter row this
#: file wrote on an earlier run -- including a run against deliberately broken code during
#: mutation testing -- would otherwise be counted again by a nonce derived from the same inputs.
#: Constant within one run, so Hypothesis can still shrink.
_RUN = secrets.token_hex(4)


def _signature(raw: bytes) -> str:
    return hmac.new(main.EVENT_SECRET.encode(), raw, hashlib.sha256).hexdigest()


@st.composite
def damaged_cases(draw):
    """A damaged payload carrying an Event_Id unique to this example.

    The Event_Id is an envelope key and `damaged_payload` only ruins per-event props, so setting
    it cannot change which reason the payload earns. It is what makes "exactly one row" a
    counted fact rather than a global tally that other examples move.
    """
    case = draw(damaged_payload())
    nonce = hashlib.sha256(
        json.dumps(case.body, sort_keys=True, default=str).encode()
        + "".join(sorted(case.damaged)).encode()
        + _RUN.encode()
    ).hexdigest()[:24]
    body = dict(case.body)
    body["event_id"] = nonce
    return body, case.event, case.damaged, nonce


@pytest.fixture(scope="module")
def client():
    migrate.run()
    return TestClient(main.app)


def _downstream() -> tuple[int, int]:
    """Rows in the two tables a rejected payload must not reach."""
    payments = one("SELECT count(*) AS n FROM payments")["n"]
    commissions = one("SELECT count(*) AS n FROM commissions")["n"]
    return payments, commissions


def _letters(nonce: str) -> int:
    """Dead-letter rows recorded for this nonce so far."""
    return one("SELECT count(*) AS n FROM ingest_dead_letters WHERE body LIKE %s",
               ("%" + nonce + "%",))["n"]


@settings(max_examples=80, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(case=damaged_cases())
def test_a_rejected_payload_is_recorded_once_and_goes_no_further(client, case):
    """Property 2 (R2.3, R2.4, R3.6).

    The dead-letter claim is measured as a delta across the one delivery, not as a total.
    Hypothesis re-executes an example while shrinking, and each execution is a real delivery
    that earns its own row, so a total would be asserting how many times the framework ran the
    test. The delta is the property: one delivery, one row.
    """
    body, event, damaged, nonce = case
    raw = json.dumps(body, default=str).encode()

    before_downstream = _downstream()
    before_letters = _letters(nonce)
    answer = client.post("/events", content=raw, headers={"X-Signature": _signature(raw)})

    # R2.3 and R2.4: a required value missing is a 422, not a quiet acceptance.
    assert answer.status_code == 422, (answer.status_code, sorted(damaged))

    # R3.6: this delivery recorded exactly one row.
    assert _letters(nonce) - before_letters == 1, (
        "a rejection must be recorded once", sorted(damaged))

    row = one("SELECT reason, event_name FROM ingest_dead_letters WHERE body LIKE %s"
              " ORDER BY id DESC LIMIT 1", ("%" + nonce + "%",))
    # Membership, not equality: which damaged field the contract reports is its own business.
    assert row["reason"] in {"missing_" + field for field in damaged}, (
        row["reason"], sorted(damaged))
    assert row["event_name"] == event

    # Nothing downstream: no Event_Store row, no payment, no commission.
    assert not one("SELECT 1 AS hit FROM product_events WHERE event_id = %s", (nonce,))
    assert _downstream() == before_downstream

    # And the answer echoes nothing: `Rejected` carries the reason value and no payload bytes.
    assert nonce not in answer.text
    assert answer.json()["detail"] == row["reason"]


def test_each_delivery_of_the_same_bad_payload_is_its_own_rejection(client):
    """The dead-letter store is a log of rejections, not a set of distinct bad payloads.

    Two deliveries earn two rows. De-duplicating here would be the wrong read of R3.6: the
    duplicate index belongs on `product_events.event_id`, where it stops one *accepted* event
    being recorded twice. A bridge retrying a malformed payload is information an admin wants
    to see, not noise to collapse.
    """
    nonce = "once-" + _RUN + secrets.token_hex(3)
    raw = json.dumps({"event": "payment_succeeded", "email": "a@b.co", "event_id": nonce,
                      "props": {"plan": "pro"}}).encode()

    for expected in (1, 2):
        answer = client.post("/events", content=raw, headers={"X-Signature": _signature(raw)})
        assert answer.status_code == 422
        rows = one("SELECT count(*) AS n FROM ingest_dead_letters WHERE body LIKE %s",
                   ("%" + nonce + "%",))["n"]
        assert rows == expected

    assert not one("SELECT 1 AS hit FROM product_events WHERE event_id = %s", (nonce,))


def test_an_oversized_body_is_recorded_as_too_large(client):
    """R3.6 covers every rejection, not only the missing-field ones. `too_large` is the one
    non-422 in the vocabulary, and it is refused on size before anything is parsed -- so the
    recorded body is the truncated text and the reason is still written."""
    nonce = "big-" + _RUN + secrets.token_hex(3)
    filler = "x" * 70000
    raw = json.dumps({"event": "signed_up", "email": "a@b.co", "event_id": nonce,
                      "props": {"note": filler}}).encode()
    assert len(raw) > 65536

    before = _downstream()
    answer = client.post("/events", content=raw, headers={"X-Signature": _signature(raw)})
    assert answer.status_code == 413
    assert answer.json()["detail"] == "too_large"

    assert one("SELECT count(*) AS n FROM ingest_dead_letters WHERE reason = %s"
               " AND body LIKE %s", ("too_large", "%" + nonce + "%"))["n"] == 1
    assert not one("SELECT 1 AS hit FROM product_events WHERE event_id = %s", (nonce,))
    assert _downstream() == before
