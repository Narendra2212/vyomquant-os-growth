"""Property 1: signature verification admits exactly the correctly signed bodies.

Feature: saas-data-integration
Property 1: Signature verification admits exactly the correctly signed bodies
Validates: Requirements 1.2, 1.3

Stated as a biconditional, which is what "exactly" means and what makes the property worth
having: the request is refused with 401 **if and only if** the supplied signature is not the
digest Growth_OS computes over the raw body. Asserting only that a bad signature is refused
would pass against a route that refused everything; asserting only that a good one is admitted
would pass against a route that admitted everything. 401 is reachable from nowhere else in this
handler, so the biconditional is exact rather than approximate.

A refusal has to write **nothing at all** -- no Event_Store row (R1.3) and no dead-letter row
either. The second half is the one worth testing: a dead-letter table an unauthenticated request
can write to is not a dead-letter store, it is an unauthenticated write endpoint, and R3.6 asks
for a table an admin reads.

The nine signature variants are chosen so each fails for a different reason a real caller could
hit: a case-folded digest, because `compare_digest` is case-sensitive and hex has two spellings;
a `sha256=` prefix, because several webhook conventions use one and this bridge does not; a
digest of the same payload under a different secret, which is what a rotated key looks like; and
a digest over a re-serialised body, which is what signing the parsed object instead of the bytes
looks like.

Needs a database, to prove the two tables are untouched.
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

from saas_strategies import valid_payload  # noqa: E402

#: Salts every nonce below. Unique per run rather than per process, because a row this
#: file wrote on an earlier run -- including a run against deliberately broken code during
#: mutation testing -- would otherwise be found by a nonce derived from the same inputs
#: and read as a leak. Constant within one run, so Hypothesis can still shrink: the
#: example database stores the drawn body and variant, and the nonce is recomputed.
_RUN = secrets.token_hex(4)


def digest(raw: bytes, secret: str | None = None) -> str:
    """The digest the route computes. Derived from `main.EVENT_SECRET` rather than from a
    literal, so the test follows the configured secret instead of restating it."""
    key = (secret if secret is not None else main.EVENT_SECRET).encode()
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


#: Each variant returns a signature for a body, and says whether it is the correct one. Nine
#: ways to be wrong, one way to be right.
VARIANTS = {
    "correct": lambda raw: digest(raw),
    "uppercased": lambda raw: digest(raw).upper(),
    "truncated": lambda raw: digest(raw)[:-1],
    "extended": lambda raw: digest(raw) + "0",
    "flipped": lambda raw: ("1" if digest(raw)[0] != "1" else "2") + digest(raw)[1:],
    "empty": lambda raw: "",
    "prefixed": lambda raw: "sha256=" + digest(raw),
    "padded": lambda raw: " " + digest(raw) + " ",
    "other_secret": lambda raw: digest(raw, "a-different-secret"),
    "other_body": lambda raw: digest(raw + b"x"),
}

#: Bodies worth signing: a payload the contract accepts, and arbitrary bytes. Both matter -- the
#: gate runs before anything is parsed, so an unparseable body is as much its business as a
#: valid one.
BODIES = st.one_of(
    valid_payload().map(lambda payload: json.dumps(payload).encode()),
    st.binary(min_size=0, max_size=160),
    st.text(min_size=0, max_size=160).map(lambda text: text.encode()),
)


@pytest.fixture(scope="module")
def client():
    migrate.run()
    return TestClient(main.app)


def _counts() -> tuple[int, int]:
    """Rows in the two tables a refusal must leave untouched."""
    events = one("SELECT count(*) AS n FROM product_events")["n"]
    letters = one("SELECT count(*) AS n FROM ingest_dead_letters")["n"]
    return events, letters


def _with_nonce(base: bytes, nonce: str) -> bytes:
    """The body, made unique to this (body, variant) pair.

    Global row counts are a fragile measure in a suite that shares one database, and they are
    ambiguous here for a sharper reason: a body signed correctly in one example writes a row,
    so the same body signed badly in another example would find that row and look like a leak.
    Carrying the variant into the nonce gives every pair its own body, which makes "this request
    wrote nothing" an exact statement rather than a count that happened to hold.

    Derived from the input rather than drawn at random, so an example replays identically and
    Hypothesis can shrink it.
    """
    try:
        parsed = json.loads(base)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        parsed["event_id"] = nonce
        return json.dumps(parsed, separators=(",", ":")).encode()
    return base + b"##" + nonce.encode()


@st.composite
def signed_cases(draw):
    """A body, a signature variant, and the nonce that identifies this pair in the tables."""
    base = draw(BODIES)
    variant = draw(st.sampled_from(sorted(VARIANTS)))
    nonce = hashlib.sha256(base + variant.encode() + _RUN.encode()).hexdigest()[:24]
    return _with_nonce(base, nonce), variant, nonce


def _trace(nonce: str) -> list[str]:
    """Which of the two tables, if any, holds a row for this nonce."""
    found = []
    if one("SELECT 1 AS hit FROM product_events WHERE event_id = %s LIMIT 1", (nonce,)):
        found.append("product_events")
    if one("SELECT 1 AS hit FROM ingest_dead_letters WHERE body LIKE %s LIMIT 1",
           ("%" + nonce + "%",)):
        found.append("ingest_dead_letters")
    return found


@settings(max_examples=120, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(case=signed_cases())
def test_the_request_is_refused_exactly_when_the_signature_is_wrong(client, case):
    """Property 1 (R1.2, R1.3). The biconditional, and the silence that has to go with it."""
    raw, variant, nonce = case
    answer = client.post("/events", content=raw,
                         headers={"X-Signature": VARIANTS[variant](raw)})

    assert (answer.status_code == 401) is (variant != "correct"), (variant, answer.status_code)

    if variant == "correct":
        # Past the gate. What happens next is the payload contract, not this property.
        assert answer.status_code in (200, 202, 413, 422), answer.status_code
    else:
        # R1.3: no Event_Store row, and no dead-letter row either.
        assert _trace(nonce) == [], (variant, "a refused request wrote a row")


@settings(max_examples=50, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(payload=valid_payload())
def test_the_digest_is_over_the_raw_bytes_not_the_parsed_object(client, payload):
    """R1.2 says the digest is of the raw request body. A signature computed over a re-rendered
    body is what signing the parsed object looks like, and it has to be refused even though the
    two bodies carry identical JSON. Pretty-printing is the cheapest way to change the bytes
    while leaving the meaning alone."""
    compact = json.dumps(payload, separators=(",", ":")).encode()
    pretty = json.dumps(payload, indent=2, sort_keys=True).encode()
    if compact == pretty:
        return

    # Admitted first, so the refusal below is known to be about the bytes rather than about the
    # body being unacceptable for some other reason -- and so the only request between the count
    # snapshot and the assertion is the refused one.
    assert client.post("/events", content=pretty,
                       headers={"X-Signature": digest(pretty)}).status_code in (200, 202)

    before = _counts()
    answer = client.post("/events", content=pretty,
                         headers={"X-Signature": digest(compact)})
    assert answer.status_code == 401
    assert _counts() == before


def test_an_unconfigured_secret_refuses_everything(client, monkeypatch):
    """`not EVENT_SECRET or not compare_digest(...)` fails closed, and that order matters.

    With no secret set, the computed digest is an HMAC under an empty key -- a value a caller
    can compute as easily as the server. Admitting it would make an unconfigured deployment
    accept every request rather than none, which is the opposite of what a missing credential
    should mean.
    """
    raw = b'{"event":"signed_up","email":"a@b.co","event_id":"e-unconfigured"}'
    monkeypatch.setattr(main, "EVENT_SECRET", "")
    before = _counts()

    for signature in ("", hmac.new(b"", raw, hashlib.sha256).hexdigest()):
        answer = client.post("/events", content=raw, headers={"X-Signature": signature})
        assert answer.status_code == 401, signature

    assert _counts() == before
