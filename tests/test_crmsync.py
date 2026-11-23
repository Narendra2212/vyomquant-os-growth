"""Example tests for `growth_api/app/crmsync.py` (spec task 15.3).

Feature: saas-data-integration
Validates: Requirements 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 19.7

Example-based rather than generated: these pin the call *order* and the wire *bodies* against a
recorded stub, which is where this module's mistakes live. Property 17 (one person per email
under any delivery order or case) and Property 29 (bounded retry over a batch) are tasks 15.4
and 15.5 and generate their inputs; the overlap here is deliberate, because a module that only
had a Hypothesis test would have no cheap failure to read when the shape of a Twenty call
changed.

Five claims are worth naming, because each one was reached by breaking the module deliberately
and finding that nothing failed:

**The id is stored before the field write.** `_attempt` writes `twenty_person_id` the moment it
knows it, not after the PATCH succeeds. Store it later and a PATCH that fails loses the id, the
next attempt sees a NULL, and it creates a *second* Twenty person -- a duplicate introduced by
the retry that exists to prevent data loss.

**`attempts` is assigned, not incremented.** Property 29 bounds the recorded count by
`CRM_SYNC_MAX_ATTEMPTS`, and an increment breaks that bound the second time one address is
synced.

**`synced_at` marks a completed sync only.** An exhausted row carries NULL there even though it
passed through `state = 'linked'` while it held an id and was still retrying. Only one input
separates those two readings, and it is the test named for it below.

**The key is lower-cased; the CRM record is not.** A mixed-case address is the only input that
can tell the local key apart from the value a person reads in Twenty.

**The two wire bodies mirror `integrations._validated_payload`.** `call_action` takes a prepared
body, so this module builds its own and the mirror is the risk. Asserting the two agree turns an
edit to either into a test failure instead of a PATCH that silently writes the wrong field.

Needs a database.
"""
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402

from growth_api.app import auth, crmsync, integrations, jobs, migrate  # noqa: E402
from growth_api.app.db import one  # noqa: E402

#: Salts every address this file writes. Unique per run, because a `crm_links` row or a
#: dead-letter row left by an earlier run -- including a run against deliberately broken code
#: during mutation testing -- would otherwise be read as this run's. Constant within one run.
_RUN = secrets.token_hex(4)

#: The only three catalog actions this module may ever call (R19.7). A fourth appearing here is
#: the review this assertion exists to force.
_PERMITTED_ACTIONS = {"find_person", "create_person", "update_person"}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


class _Stub:
    """Records every outbound call and answers from a script."""

    def __init__(self, found=None, created="tw-created", fail=False):
        self.calls = []
        self.found = found
        self.created = created
        self.fail = fail

    @property
    def actions(self):
        return [c["action"] for c in self.calls]

    def body_for(self, action):
        for call in self.calls:
            if call["action"] == action:
                return call["payload"]
        return None

    def __call__(self, provider, action, *, path_params=None, query=None, payload=None,
                 timeout=10):
        assert provider == "twenty", provider
        assert action in _PERMITTED_ACTIONS, action
        self.calls.append({"action": action, "path_params": dict(path_params or {}),
                           "payload": payload})
        if self.fail:
            raise HTTPException(status_code=502, detail="twenty API returned HTTP 500.")
        if action == "find_person":
            people = [{"id": self.found}] if self.found else []
            return 200, {"data": {"people": people}}
        if action == "create_person":
            return 201, {"data": {"createPerson": {"id": self.created}}}
        return 200, {"data": {"updatePerson": {"id": path_params["person_id"]}}}


@pytest.fixture
def stub(monkeypatch):
    """`call_action` replaced in the crmsync namespace, and the backoff made instant.

    `_pause` is patched rather than `time.sleep`, so the delays are observable and nothing else
    in the process is silenced. The list it appends to is the sequence Property 29 reasons about.
    """
    s = _Stub()
    monkeypatch.setattr(crmsync, "call_action", s)
    s.delays = []
    monkeypatch.setattr(crmsync, "_pause", s.delays.append)
    return s


def _addr(label):
    return "crm-" + label + "-" + _RUN + "@example.invalid"


def _link(email):
    return one("SELECT * FROM crm_links WHERE email_lower = %s", (email.lower(),))


def _links_for(email):
    return one("SELECT count(*) AS n FROM crm_links WHERE email_lower = %s",
               (email.lower(),))["n"]


def _dead_letters_for(email):
    """Dead-letter rows this run wrote for one address.

    Filtered on the salted address rather than counted in total, so a row from another test in
    this file or from an earlier run cannot be mistaken for this one. The wildcards live in the
    parameter, not in the SQL, which also sidesteps the literal-percent trap `db.q` documents.
    """
    return one("""SELECT count(*) AS n FROM ingest_dead_letters
                  WHERE reason = %s AND body LIKE %s""",
               (crmsync.DEAD_LETTER_REASON, "%" + email.lower() + "%"))["n"]


# ---------------- the happy paths (R19.1, R19.2, R19.3, R19.4) ----------------

def test_a_fresh_address_is_looked_up_then_created_then_field_written(stub):
    email = _addr("fresh")
    stub.found = None
    stub.created = "tw-fresh"

    assert crmsync.sync_person(email, name="Ada L", subscription_state="subscribed") == "linked"

    assert stub.actions == ["find_person", "create_person", "update_person"]
    # The lookup filters on the lower-cased key (R19.3).
    assert stub.calls[0]["path_params"] == {"email": email.lower()}
    assert stub.body_for("create_person") == {
        "name": "Ada L", "emails": {"primaryEmail": email}, "jobTitle": ""}
    # The name went out with the create, so the field write carries only what is left (R19.2).
    assert stub.body_for("update_person") == {"subscriptionState": "subscribed"}

    row = _link(email)
    assert (row["state"], row["twenty_person_id"], row["attempts"]) == ("linked", "tw-fresh", 1)
    assert row["last_error"] is None
    assert row["synced_at"] is not None


def test_the_key_is_lower_cased_while_the_created_record_keeps_its_capitalisation(stub):
    """R19.3 keys on the lower-cased address; the CRM record is for a person to read.

    A mixed-case address is the only input that can tell those two apart, so it is the only
    input that catches a create body built from the key instead of from the argument.
    """
    email = "Ada.Lovelace-" + _RUN + "@Example.Invalid"
    stub.found = None
    stub.created = "tw-mixed"

    assert crmsync.sync_person(email, name="Ada") == "linked"

    assert stub.calls[0]["path_params"] == {"email": email.lower()}
    assert stub.body_for("create_person")["emails"] == {"primaryEmail": email}
    assert _link(email)["email_lower"] == email.lower()
    assert _links_for(email) == 1


def test_a_person_already_in_twenty_is_linked_and_never_created(stub):
    email = _addr("existing")
    stub.found = "tw-existing"

    assert crmsync.sync_person(email, name="Grace H", subscription_state="subscribed") == "linked"

    assert "create_person" not in stub.actions
    assert stub.actions == ["find_person", "update_person"]
    # Found rather than created, so the name was never sent and belongs in the field write.
    assert stub.body_for("update_person") == {"name": "Grace H",
                                              "subscriptionState": "subscribed"}
    assert _link(email)["twenty_person_id"] == "tw-existing"


def test_a_repeat_delivery_in_another_case_adds_no_row_and_creates_no_person(stub, monkeypatch):
    """R19.3, R19.4: the key is the lower-cased address, so case is not identity."""
    email = _addr("case")
    stub.found = None
    stub.created = "tw-case"
    crmsync.sync_person(email, name="First", subscription_state="subscribed")

    before = _links_for(email)
    second = _Stub(found="tw-WRONG", created="tw-WRONG")
    monkeypatch.setattr(crmsync, "call_action", second)

    assert crmsync.sync_person(email.upper(), name="Second",
                               subscription_state="cancelled") == "linked"

    assert _links_for(email) == before == 1
    assert second.actions == ["update_person"], "a known id needs no lookup and no create"
    assert _link(email)["twenty_person_id"] == "tw-case"
    # The last change in the sequence is what the record carries (Property 17's final clause).
    assert second.body_for("update_person") == {"name": "Second",
                                                "subscriptionState": "cancelled"}


def test_an_empty_field_write_is_skipped_rather_than_sent(stub):
    """A PATCH carrying nothing is the inert write `_validated_payload` answers with a 422."""
    email = _addr("nofields")
    stub.found = "tw-nofields"

    assert crmsync.sync_person(email, name=None, subscription_state=None) == "linked"

    assert stub.actions == ["find_person"]
    assert _link(email)["state"] == "linked"


# ---------------- the retry bound (R19.5, R19.6) ----------------

def test_attempts_are_bounded_and_exhaustion_records_one_dead_letter(stub, monkeypatch):
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "5")
    email = _addr("exhaust")
    stub.fail = True
    before = _dead_letters_for(email)

    assert crmsync.sync_person(email, name="Zed", subscription_state="subscribed") == "failed"

    row = _link(email)
    assert row["state"] == "failed"
    assert row["attempts"] == 5
    # Assigned, not incremented: the recorded count never exceeds the configured limit.
    assert row["attempts"] <= crmsync._max_attempts()
    assert row["last_error"] == "twenty API returned HTTP 500."
    assert row["synced_at"] is None, "an exhausted record has not synced"
    assert _dead_letters_for(email) - before == 1
    assert len(stub.calls) == 5, "one remote call per attempt, and no more"
    # Four gaps between five attempts, non-decreasing and under the documented ceiling.
    assert stub.delays == sorted(stub.delays)
    assert len(stub.delays) == 4
    assert all(0 < d <= crmsync._MAX_DELAY_SECONDS * (1 + crmsync._JITTER_FRACTION)
               for d in stub.delays)


def test_a_lowered_attempt_limit_is_honoured(stub, monkeypatch):
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "2")
    email = _addr("twoattempts")
    stub.fail = True

    assert crmsync.sync_person(email, subscription_state="subscribed") == "failed"

    assert _link(email)["attempts"] == 2
    assert len(stub.calls) == 2
    assert len(stub.delays) == 1


def test_an_unparseable_attempt_limit_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "not-a-number")
    assert crmsync._max_attempts() == crmsync._DEFAULT_MAX_ATTEMPTS
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "0")
    assert crmsync._max_attempts() == 1, "zero attempts would claim and never call Twenty"


def test_a_failed_field_write_after_a_create_never_creates_a_second_person(monkeypatch):
    """The retry must not duplicate what the previous attempt already created (R19.4)."""
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(crmsync, "_pause", lambda s: None)
    email = _addr("recover")
    patches = {"n": 0}
    inner = _Stub(found=None, created="tw-recover")

    def flaky(provider, action, **kwargs):
        if action == "update_person":
            patches["n"] += 1
            inner.calls.append({"action": action, "path_params": dict(kwargs["path_params"]),
                                "payload": kwargs["payload"]})
            if patches["n"] == 1:
                raise HTTPException(status_code=502, detail="twenty API returned HTTP 500.")
            return 200, {"data": {"updatePerson": {"id": "tw-recover"}}}
        return inner(provider, action, **kwargs)

    monkeypatch.setattr(crmsync, "call_action", flaky)

    assert crmsync.sync_person(email, name="Flaky", subscription_state="subscribed") == "linked"

    assert inner.actions.count("create_person") == 1
    assert inner.actions.count("find_person") == 1, "the stored id needs no second lookup"
    row = _link(email)
    assert (row["state"], row["twenty_person_id"], row["attempts"]) == ("linked", "tw-recover", 2)
    assert row["last_error"] is None, "a recovered record carries no stale error"


def test_a_stored_id_whose_field_write_never_lands_is_not_recorded_as_synced(monkeypatch):
    """The only input that separates "we know the person id" from "the record is synced".

    The id is stored as soon as it is known, which moves the row through `state = 'linked'`
    while it is still retrying. If `synced_at` were written there too, an exhausted record
    would carry a completion time it never earned.
    """
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "2")
    monkeypatch.setattr(crmsync, "_pause", lambda s: None)
    email = _addr("halfdone")

    def create_then_refuse(provider, action, **kwargs):
        if action == "find_person":
            return 200, {"data": {"people": []}}
        if action == "create_person":
            return 201, {"data": {"createPerson": {"id": "tw-halfdone"}}}
        raise HTTPException(status_code=502, detail="twenty API returned HTTP 500.")

    monkeypatch.setattr(crmsync, "call_action", create_then_refuse)

    assert crmsync.sync_person(email, subscription_state="subscribed") == "failed"

    row = _link(email)
    assert row["twenty_person_id"] == "tw-halfdone", "the id is kept, so no second create"
    assert row["state"] == "failed"
    assert row["synced_at"] is None, "a record whose field write never landed has not synced"
    assert row["attempts"] == 2


def test_a_failed_record_is_retried_by_a_later_event(stub, monkeypatch):
    """`failed` is the outcome of one call, not a permanent refusal to ever sync again."""
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "1")
    email = _addr("revive")
    stub.fail = True
    assert crmsync.sync_person(email, subscription_state="subscribed") == "failed"
    assert _link(email)["state"] == "failed"

    healthy = _Stub(found="tw-revive")
    monkeypatch.setattr(crmsync, "call_action", healthy)
    assert crmsync.sync_person(email, subscription_state="cancelled") == "linked"

    row = _link(email)
    assert (row["state"], row["twenty_person_id"]) == ("linked", "tw-revive")
    assert row["last_error"] is None


def test_an_unreadable_create_response_fails_rather_than_guessing(monkeypatch):
    """No id in the answer means no id recorded: the attempt fails and retries."""
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "1")
    monkeypatch.setattr(crmsync, "_pause", lambda s: None)
    email = _addr("noid")

    def no_id(provider, action, **kwargs):
        if action == "find_person":
            return 200, {"data": {"people": []}}
        return 201, {"data": {"createPerson": {}}}

    monkeypatch.setattr(crmsync, "call_action", no_id)

    assert crmsync.sync_person(email, name="X") == "failed"
    row = _link(email)
    assert row["twenty_person_id"] is None
    assert row["state"] == "failed"


def test_a_non_http_failure_contributes_only_its_type_name(stub, monkeypatch):
    """`last_error` is read on an admin page, so an arbitrary exception's message -- which can
    quote the data that caused it -- never reaches it."""
    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "1")
    email = _addr("typeonly")

    def boom(provider, action, **kwargs):
        raise ZeroDivisionError("secret-ish detail that must not be stored")

    monkeypatch.setattr(crmsync, "call_action", boom)

    assert crmsync.sync_person(email, name="X") == "failed"
    stored = _link(email)["last_error"]
    assert "ZeroDivisionError" in stored
    assert "secret-ish" not in stored


# ---------------- the pure parts ----------------

def test_backoff_delays_climb_then_hold_at_the_ceiling():
    plain = [crmsync._delay_seconds(n, jitter=False) for n in range(1, 9)]
    assert plain == [1.0, 2.0, 4.0, 8.0, 16.0, 16.0, 16.0, 16.0]
    assert plain == sorted(plain)


def test_jitter_only_ever_adds_and_keeps_the_sequence_increasing():
    """Jitter is added, never subtracted, and capped at a quarter of the base, so attempt n's
    worst case stays under attempt n+1's best case. Full jitter would break Property 29's
    non-decreasing claim for a reason unrelated to the retry bound."""
    for attempt in range(1, 6):
        base = crmsync._delay_seconds(attempt, jitter=False)
        observed = [crmsync._delay_seconds(attempt) for _ in range(200)]
        assert min(observed) >= base
        assert max(observed) <= base * (1 + crmsync._JITTER_FRACTION)
    assert (crmsync._delay_seconds(2, jitter=False)
            >= crmsync._delay_seconds(1, jitter=False) * (1 + crmsync._JITTER_FRACTION))


@pytest.mark.parametrize("body,expected", [
    ({"data": {"people": [{"id": "a"}]}}, "a"),
    ({"data": [{"id": "b"}]}, "b"),
    ({"data": {"createPerson": {"id": "c"}}}, "c"),
    ({"data": {"updatePerson": {"id": "d"}}}, "d"),
    ({"people": [{"id": "e"}]}, "e"),
    ({"data": {"people": {"edges": [{"node": {"id": "f"}}]}}}, "f"),
    ({"data": {"people": []}}, None),
    ({}, None),
    ({"data": {"people": [{"id": ""}]}}, None),
    ({"data": {"people": [{"name": "no id here"}]}}, None),
    ([], None),
    ("not json at all", None),
])
def test_the_person_id_reader_handles_the_shapes_and_refuses_the_rest(body, expected):
    assert crmsync._person_id(body) == expected


def test_the_person_id_reader_does_not_wander_into_unnamed_nesting():
    """A company id nested under a key the walker does not name must not be mistaken for the
    person's. Naming the containers is what makes an unexpected shape a recorded failure
    rather than a confident wrong answer."""
    assert crmsync._person_id({"data": {"company": {"id": "wrong"}}}) is None
    assert crmsync._person_id({"metadata": {"id": "wrong"}}) is None


def test_the_update_body_mirrors_the_integrations_allow_list():
    mine = crmsync._update_body(name="N", subscription_state="S")
    assert mine == integrations._validated_payload(
        "twenty", "update_person", {"name": "N", "subscriptionState": "S"})
    assert crmsync._update_body(subscription_state="S") == integrations._validated_payload(
        "twenty", "update_person", {"subscriptionState": "S"})
    assert crmsync._update_body(name="N") == integrations._validated_payload(
        "twenty", "update_person", {"name": "N"})
    assert crmsync._update_body() == {}
    # The email is not in the body: it is the value the person was found or created by, so
    # sending it could only rewrite a correctly-capitalised address with this delivery's case.
    assert "emails" not in mine


def test_the_create_body_mirrors_the_integrations_allow_list():
    assert crmsync._create_body("A@x.com", "N") == integrations._validated_payload(
        "twenty", "create_person", {"name": "N", "email": "A@x.com"})
    assert crmsync._create_body("A@x.com", None)["name"] == ""


def test_a_blank_address_is_refused_before_anything_is_written():
    for bad in ("", "   ", None):
        with pytest.raises(ValueError):
            crmsync.sync_person(bad, name="X")


# ---------------- the dispatch entry point ----------------

def test_the_handler_is_registered_under_its_kind():
    jobs.register_handlers()
    assert jobs.HANDLERS.get(crmsync.JOB_KIND) is crmsync.run_crm_sync


def test_enqueue_queues_one_job_carrying_the_derived_record_fields():
    email = _addr("enq")
    event_id = "evt-" + _RUN + "-1"
    row = crmsync.enqueue({"event_id": event_id, "event": "subscribed", "email": email,
                           "props": {"name": "Ada"}})

    assert row["kind"] == crmsync.JOB_KIND
    assert row["payload"] == {"email": email, "name": "Ada",
                              "subscription_state": "subscribed"}
    # One attempt, because `sync_person` owns the bound R19.5 names; two retry layers would
    # multiply into twenty-five calls to Twenty for one profile change.
    assert row["max_attempts"] == 1
    assert row["idempotency_key"] == crmsync.JOB_KIND + ":" + event_id


def test_enqueue_is_idempotent_for_one_event_id():
    email = _addr("enqdup")
    event_id = "evt-" + _RUN + "-2"
    payload = {"event_id": event_id, "event": "cancelled", "email": email, "props": {}}

    first = crmsync.enqueue(payload)
    second = crmsync.enqueue(payload)

    assert second["id"] == first["id"]
    assert one("SELECT count(*) AS n FROM jobs WHERE idempotency_key = %s",
               (crmsync.JOB_KIND + ":" + event_id,))["n"] == 1


def test_enqueue_without_an_event_id_takes_no_idempotency_key():
    row = crmsync.enqueue({"event": "subscribed", "email": _addr("nokey"), "props": {}})
    assert row["idempotency_key"] is None


def test_enqueue_refuses_a_payload_with_no_address():
    with pytest.raises(ValueError):
        crmsync.enqueue({"event": "subscribed", "email": "", "props": {}})


@pytest.mark.parametrize("event,props,expected", [
    ("subscribed", {}, "subscribed"),
    ("cancelled", {}, "cancelled"),
    # `subscribed` and `cancelled` *are* states, so a plan prop does not override them.
    ("subscribed", {"plan": "pro"}, "subscribed"),
    # `plan_changed` names no state, so the new plan is the state it announces.
    ("plan_changed", {"plan": "pro"}, "pro"),
    # ...and nothing at all when the delivery carried no plan: writing "plan_changed" into a
    # subscription-state field would record an event name where a state belongs.
    ("plan_changed", {}, None),
    ("plan_changed", {"plan": "   "}, None),
    ("signed_up", {"plan": "pro"}, None),
])
def test_the_subscription_state_comes_from_the_event_or_the_plan(event, props, expected):
    assert crmsync._subscription_state_of(event, props) == expected


def test_the_handler_runs_one_sync_and_reports_its_state(stub, monkeypatch):
    """An exhausted record returns a state rather than raising: the outcome is already recorded
    in `crm_links` and in a dead-letter row, and a job failure would mean "re-run this"."""
    email = _addr("handler")
    stub.found = "tw-handler"
    job = {"payload": {"email": email.upper(), "name": "H",
                       "subscription_state": "subscribed"}}

    assert crmsync.run_crm_sync(job) == {"state": "linked", "email_lower": email.lower()}

    monkeypatch.setenv("CRM_SYNC_MAX_ATTEMPTS", "1")
    stub.fail = True
    assert crmsync.run_crm_sync({"payload": {"email": _addr("handlerfail")}})["state"] == "failed"
