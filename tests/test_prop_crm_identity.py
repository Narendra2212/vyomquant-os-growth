"""Property 17: one Twenty person per email, under any delivery order or letter case.

Feature: saas-data-integration
Property 17: One Twenty person per email, under any delivery order or letter case
Validates: Requirements 19.1, 19.2, 19.3, 19.4

For any sequence of profile and subscription changes for one address -- repeats and arbitrary
case variations included -- exactly one `crm_links` row and exactly one Twenty person record
exist for it, and that record carries the name and subscription state from the last change that
supplied one.

THE SEQUENCE IS DRIVEN THROUGH `enqueue` AND THE JOB HANDLER, not through `sync_person`
directly. The property is stated over *changes arriving at Event_Ingest*, and the derivation from
an event to a record field is part of what it claims: `_subscription_state_of` turns `subscribed`
into a state and `plan_changed` into a plan, and a test that called `sync_person` with a state
already in hand would assert the easy half and skip that.

TWO CLARIFICATIONS THE PROPERTY STATEMENT COMPRESSES, both load bearing.

**"Arbitrary case variations" means variations that share the key.** R19.3 keys the record on
`lower(email)`, so two strings that lower-case differently are two different people by
definition, not one person in different letters. That is not a quibble: `"ß".upper()` is `"SS"`
and `"SS".lower()` is `"ss"`, so a naive per-character case flip can produce a variant whose key
differs from the original's. `case_variants` keeps only variants that fold to the same key, and
asserts it rather than assuming it.

**"The name and subscription state from the last change" means the last change that supplied
one.** A delivery carrying no name is not an instruction to clear the name: `_usable` returns
None, the field is omitted from the PATCH, and whatever Twenty holds stands. R19.2 names exactly
that case -- "a subscription state change updates the state on its own" -- so the generator
allows either field to be absent and the expectation is last-supplied-wins. The one asymmetry is
the create, which writes `name or ""`, so an address whose every delivery omitted the name ends
up with an empty name rather than no name at all.

Needs a database.
"""
import os
import secrets

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, crmsync, migrate  # noqa: E402
from growth_api.app.db import one  # noqa: E402

#: Salts every generated address. Unique per run, because `crm_links` is keyed on the address and
#: a row this file wrote on an earlier run -- including a run against deliberately broken code
#: during mutation testing -- would otherwise be read as this run's claim. Constant within one
#: run, so Hypothesis can still shrink a counterexample.
_RUN = secrets.token_hex(4)

#: Incremented once per *execution* of the property, so each execution owns an address no other
#: execution has touched. Shrinking re-runs an example, and each re-run is a real sequence of
#: deliveries against a real table, so sharing an address across re-runs would let one execution
#: read another's rows and report a duplicate that never happened.
_counter = {"n": 0}

#: Local parts kept plain. The adversarial address shapes belong to Property 16 and `mask_email`;
#: here an address only has to be insertable and to have a meaningful upper and lower case.
_LOCAL = st.from_regex(r"\A[a-zA-Z][a-zA-Z0-9._-]{0,10}\Z")

_NAMES = st.one_of(st.none(), st.from_regex(r"\A[A-Z][a-z]{1,8}( [A-Z][a-z]{1,8})?\Z"))
_PLANS = st.one_of(st.none(), st.sampled_from(("starter", "pro", "scale")))
_EVENTS = st.sampled_from(("subscribed", "cancelled", "plan_changed"))


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


def _fresh_address(local):
    """One address per execution: the drawn local part, the run salt and an execution counter."""
    _counter["n"] += 1
    return local + "-" + _RUN + "-" + str(_counter["n"]) + "@example.invalid"


@st.composite
def case_variants(draw, address):
    """A case variation of `address` that folds to the same key.

    Built by flipping each character's case independently rather than by `.upper()` on the whole
    string, so the generated variants include the mixed forms a bridge actually sends. Variants
    that do not fold back to the same key are discarded: see the module docstring on `"ß"`.
    """
    flips = draw(st.lists(st.booleans(), min_size=len(address), max_size=len(address)))
    variant = "".join(c.upper() if flip else c.lower() for c, flip in zip(address, flips))
    assume(variant.lower() == address.lower())
    return variant


@st.composite
def delivery_sequences(draw):
    """One address, a small pool of changes for it, and a sequence of deliveries from that pool.

    Repeats come from the pool being smaller than the sequence rather than from a separate
    "repeat" flag, which is what makes a redelivery indistinguishable from the first delivery --
    the thing R19.4 is actually about.
    """
    address = _fresh_address(draw(_LOCAL))
    pool_size = draw(st.integers(min_value=1, max_value=3))
    pool = []
    for _ in range(pool_size):
        pool.append({
            "event": draw(_EVENTS),
            "email": draw(case_variants(address)),
            "name": draw(_NAMES),
            "plan": draw(_PLANS),
        })
    count = draw(st.integers(min_value=1, max_value=6))
    deliveries = [pool[draw(st.integers(min_value=0, max_value=pool_size - 1))]
                  for _ in range(count)]
    return address, deliveries


class FakeTwenty:
    """A Twenty instance with the one behaviour that matters: people keyed by primary email.

    Deliberately *not* unique on the email. The design rejected a Twenty-side unique constraint
    precisely because it cannot be relied on, so a fake that enforced one would prove the
    property against a remote system Growth_OS does not have. Duplicates are possible here, and
    the test asserts none appear.
    """

    def __init__(self):
        self.people = {}
        self.next_id = 0
        self.actions = []

    def __call__(self, provider, action, *, path_params=None, query=None, payload=None,
                 timeout=10):
        assert provider == "twenty", provider
        self.actions.append(action)

        if action == "find_person":
            wanted = path_params["email"]
            found = [pid for pid, rec in sorted(self.people.items())
                     if rec["primaryEmail"].lower() == wanted]
            return 200, {"data": {"people": [{"id": pid} for pid in found[:1]]}}

        if action == "create_person":
            pid = "tw-" + str(self.next_id)
            self.next_id += 1
            self.people[pid] = {"name": payload["name"],
                                "primaryEmail": payload["emails"]["primaryEmail"],
                                "subscriptionState": None}
            return 201, {"data": {"createPerson": {"id": pid}}}

        if action == "update_person":
            # KeyError rather than a tolerant default: a PATCH against an id this fake never
            # issued is crmsync inventing a person, which must fail loudly.
            record = self.people[path_params["person_id"]]
            if "name" in payload:
                record["name"] = payload["name"]
            if "subscriptionState" in payload:
                record["subscriptionState"] = payload["subscriptionState"]
            if "emails" in payload:
                record["primaryEmail"] = payload["emails"]["primaryEmail"]
            return 200, {"data": {"updatePerson": {"id": path_params["person_id"]}}}

        raise AssertionError("crmsync called an uncatalogued action: " + action)


def _state_of(event, plan):
    """R19.2's derivation, restated here rather than imported from the module under test.

    The duplication is the point. An expectation computed by calling
    `crmsync._subscription_state_of` would move in lockstep with any change to it, so a mutation
    that broke the derivation would break both sides and the property would still pass -- the
    test would be asserting that the function agrees with itself.
    """
    if event in ("subscribed", "cancelled"):
        return event
    if event == "plan_changed":
        return plan.strip() if isinstance(plan, str) and plan.strip() else None
    return None


def _expected(deliveries):
    """Last-supplied-wins, derived from the sequence alone."""
    name = None
    state = None
    for change in deliveries:
        if change["name"] is not None:
            name = change["name"]
        supplied = _state_of(change["event"], change["plan"])
        if supplied is not None:
            state = supplied
    return name, state


@settings(max_examples=60, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(case=delivery_sequences())
def test_one_row_and_one_person_whatever_the_order_or_case(case):
    address, deliveries = case
    key = address.lower()
    twenty = FakeTwenty()

    previous = crmsync.call_action
    crmsync.call_action = twenty
    try:
        for index, change in enumerate(deliveries):
            job = crmsync.enqueue({
                "event_id": "evt-" + _RUN + "-" + str(_counter["n"]) + "-" + str(index),
                "event": change["event"],
                "email": change["email"],
                "props": {"name": change["name"], "plan": change["plan"]},
            })
            assert crmsync.run_crm_sync(job) == {"state": "linked", "email_lower": key}
    finally:
        crmsync.call_action = previous

    # R19.3, R19.4: one claim, whatever the letter case of the deliveries.
    assert one("SELECT count(*) AS n FROM crm_links WHERE email_lower = %s", (key,))["n"] == 1
    row = one("SELECT * FROM crm_links WHERE email_lower = %s", (key,))
    assert row["state"] == "linked"
    assert row["attempts"] == 1, "no failures were injected, so every sync took one attempt"

    # R19.4: one Twenty person for the address, and exactly one create across the sequence.
    matching = [pid for pid, rec in twenty.people.items() if rec["primaryEmail"].lower() == key]
    assert len(matching) == 1, twenty.people
    assert twenty.actions.count("create_person") == 1, twenty.actions
    assert row["twenty_person_id"] == matching[0]

    # R19.1, R19.2: the record carries the last change that supplied each field.
    record = twenty.people[matching[0]]
    expected_name, expected_state = _expected(deliveries)
    assert record["name"] == (expected_name if expected_name is not None else "")
    assert record["subscriptionState"] == expected_state
    # The stored address is the one the creating delivery carried, capitalisation included: the
    # key is a local concern and the record is for a person to read. Pinned to the exact string
    # rather than to its folded form, because `.lower() == key` holds for the key itself and so
    # would not notice a create body built from the key instead of from the delivery.
    assert record["primaryEmail"] == deliveries[0]["email"]


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(local=_LOCAL, flips=st.lists(st.booleans(), min_size=1, max_size=12))
def test_a_case_variant_never_looks_up_under_a_different_key(local, flips):
    """R19.3 on its own: the lookup key is the folded address, for every variant.

    Separated from the sequence property because it needs no database and no Twenty: it is a
    statement about one function, and a counterexample here is far easier to read than the same
    fault surfacing as a duplicate person six deliveries into a sequence.
    """
    address = local + "@Example.Invalid"
    variant = "".join(c.upper() if flip else c.lower()
                      for c, flip in zip(address, flips + [False] * len(address)))
    assume(variant.lower() == address.lower())
    assert crmsync._normalise(variant) == address.lower()
    assert crmsync._normalise(variant) == crmsync._normalise(address)
    # Idempotent, which is what lets the stored value and the lookup value be the same string.
    assert crmsync._normalise(crmsync._normalise(variant)) == crmsync._normalise(variant)
