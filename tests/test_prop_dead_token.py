"""Property 15: a token that is not an active Creator_Token reveals nothing.

Feature: saas-data-integration
Property 15: A token that is not an active token reveals nothing
Validates: Requirements 15.5, 16.2

Three ways a token fails to be active, because they are the three a real probe holds: a string
that was never issued, a token that was revoked, and a token that a rotation superseded. All
three have to be answered identically.

Identically is the whole of R16.2, and it is asserted as byte equality against the answer for a
string that was never issued. A 403 for a revoked token beside a 404 for an unknown one would
each reveal nothing in the narrow sense while telling a probe which creators exist, and that
distinction is what the requirement exists to remove. Status alone is too weak to assert: two
404 answers whose bodies differ leak the same fact. The equality also catches a body that
echoes the token back.

The revoked and superseded tokens belong to creators carrying referrals and commissions, so
that "reveals nothing" has something to be about. A dead token on an empty affiliate would
satisfy this property while establishing nothing.

The false-negative guard lives in the `live` fixture, which asserts the portal renders a working
creator page before any example runs. Without it, a portal answering 404 to everything would
satisfy every assertion in this file.

Needs a database.
"""
import os
import string

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import main, migrate, tokens  # noqa: E402

from creator_planting import plant  # noqa: E402
from saas_strategies import _BASE_MULTIPLE, Creator, Referral  # noqa: E402

#: The alphabet and length band a real token has: `tokens.TOKEN_BYTES` bytes rendered urlsafe.
#: A generated value in this shape exercises the lookup rather than being turned away for its
#: shape, which is where the interesting answers are. Wider text would spend most of its draws
#: on strings no caller could ever send.
_NEVER_ISSUED = st.text(alphabet=string.ascii_letters + string.digits + "-_",
                        min_size=1, max_size=64)


def _fixed(label: str, amount: int) -> Creator:
    """A `Creator` built directly rather than drawn.

    These fixtures need a creator that carries data, not a generated one, and `.example()`
    outside a test body is both discouraged by Hypothesis and needlessly random for a fixture
    that has only to exist. Built through the same `Creator` type so `fingerprints()` is the
    same list the generated properties use.
    """
    return Creator(index=0, name="Creator0" + label.capitalize(), code="c0-" + label,
                   domain="c0-" + label + ".example",
                   referrals=(Referral(email="a-r0@c0-" + label + ".example", plan="pro",
                                       base_minor=amount * _BASE_MULTIPLE,
                                       amount_minor=amount),))


@pytest.fixture(scope="module")
def client():
    migrate.run()
    return TestClient(main.app)


@pytest.fixture(scope="module")
def live(client):
    """A working creator page, and the guard that keeps this property from being vacuous."""
    subject = _fixed("live", 100_000)
    token = plant(subject)
    answer = client.get("/p/" + token)
    assert answer.status_code == 200, answer.status_code
    assert subject.name in answer.text, "the guard page does not render its own creator"
    assert subject.domain in answer.text, "the guard page renders no referred account"
    return subject, token


@pytest.fixture(scope="module")
def dead(client):
    """One revoked and one superseded token, each belonging to a creator that carries data."""
    out = {}
    revoked = _fixed("revoked", 100_001)
    token = plant(revoked)
    tokens.revoke_all(tokens.resolve(token)["id"])
    out["revoked"] = (revoked, token)

    superseded = _fixed("superseded", 100_002)
    token = plant(superseded)
    tokens.rotate(tokens.resolve(token)["id"])
    out["superseded"] = (superseded, token)
    return out


@pytest.fixture(scope="module")
def canon(client):
    """The answer for a string that was never issued. Every other refusal must equal this."""
    answer = client.get("/p/aaaa-never-issued-aaaa")
    assert answer.status_code == 404, answer.status_code
    return answer


def _assert_refused(answer, canon, live, dead):
    """404, byte-identical to the refusal for a never-issued string, and carrying no value
    belonging to any creator -- the live one or either of the dead ones."""
    assert answer.status_code == 404, answer.status_code
    assert answer.text == canon.text, "a refusal distinguishable from an unknown token"
    subjects = [live[0]] + [subject for subject, _unused in dead.values()]
    for subject in subjects:
        for value in subject.fingerprints():
            assert value not in answer.text, ("a refused token rendered a value", value)


@settings(max_examples=60, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(token=_NEVER_ISSUED)
def test_a_string_that_was_never_issued_reveals_nothing(client, live, dead, canon, token):
    """Property 15 over tokens that were never issued."""
    assume(tokens.resolve(token) is None)
    _assert_refused(client.get("/p/" + token), canon, live, dead)


@pytest.mark.parametrize("which", ["revoked", "superseded"])
def test_a_token_that_stopped_being_active_reveals_nothing(client, live, dead, canon, which):
    """Property 15 over the two ways a token that once worked stops working (R16.2).

    Parametrised rather than generated because there are exactly two lifecycle routes to a dead
    token, and naming them is clearer than drawing them.
    """
    subject, token = dead[which]
    assert subject.name not in canon.text
    _assert_refused(client.get("/p/" + token), canon, live, dead)
