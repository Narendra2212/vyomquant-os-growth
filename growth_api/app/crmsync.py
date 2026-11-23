"""CRM_Sync into Twenty CRM (task 15.3; R19.1-R19.7).

Two entry points, and the split between them is the one real design decision in this module.

`sync_person(email, *, name, subscription_state)` is the unit of work the design specifies
(design §13): claim the identity locally, reconcile it against Twenty once, then write record
fields. It owns the bounded retry R19.5 requires, so its worst case is the sum of its own
backoff delays -- about 15 seconds at the default five attempts.

`enqueue(payload)` is what `main.py`'s dispatch table actually calls, and it only queues a job.
The reason is the call site, not a preference: `/events` runs the dispatch handler
**synchronously**, after the Event_Store commit and inside the request (`main.py`
`product_event`). Running `sync_person` there would hold the SaaS_Platform's webhook open for
the whole backoff whenever Twenty is unwell, on a single API process sharing a 2 GB host with
PostgreSQL, n8n and Caddy. The bridge would time out and retry, and R3.2's de-duplication would
turn every retry into a no-op -- so the sync would be slow *and*, from the bridge's side,
unacknowledged. Queueing costs the request one INSERT, and `jobs.tick()` runs the work in the
place where a slow handler is already expected and lease-bounded.

That split also gives R19.6's "continue processing remaining records" a concrete meaning: one
record is one job, `jobs.run_one` contains a failure to the job that caused it, and an exhausted
record cannot stop the rest of the tick.

**What this module never does.** It sends no message to anybody and writes only record fields
(R19.7). That is enforced where it can be checked rather than asserted here: both writes go
through `integrations.call_action`, which refuses any pair absent from `actions.ACTIONS`, and
`actions.catalog_violations()` rule 2 confirms neither catalog path carries a transmit segment.
"""
from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any, Iterator

from fastapi import HTTPException

from . import ingest, jobs, safe
from .db import one, q
from .integrations import call_action

log = logging.getLogger("growth.crmsync")

#: The job kind `enqueue` queues and the handler below claims.
JOB_KIND = "crm_sync"

#: `ingest_dead_letters.reason` for an exhausted record (R19.6). Outside `ingest.Reason`'s
#: vocabulary on purpose: that enum describes payloads Event_Ingest *refused*, and this row
#: records a payload it accepted whose downstream sync then ran out of attempts. 007's comment
#: anticipates exactly this -- the column carries no CHECK so that an unanticipated reason is
#: stored rather than refused.
DEAD_LETTER_REASON = "crm_sync_exhausted"

#: Default for `CRM_SYNC_MAX_ATTEMPTS`, mirroring the value `scripts/sync_env_example.py`
#: already publishes in `.env.example`.
_DEFAULT_MAX_ATTEMPTS = 5

#: Ceiling on one backoff delay, in seconds -- the last value the design names. Without it a
#: raised `CRM_SYNC_MAX_ATTEMPTS` would turn `2 ** (attempt - 1)` into a delay measured in days
#: and park a worker on one record for longer than the job lease.
_MAX_DELAY_SECONDS = 16.0

#: Jitter is *added*, never subtracted, and never more than a quarter of the base delay. That
#: keeps the sequence strictly increasing while it climbs -- 1.25 * 2**(n-1) < 2**n -- which is
#: what Property 29 means by delays that are non-decreasing and bounded. Full jitter would let a
#: later delay land below an earlier one and make that property false for a reason that has
#: nothing to do with the retry bound it exists to check.
_JITTER_FRACTION = 0.25

#: The two event names that *are* a subscription state. `plan_changed` is not one: it announces a
#: state rather than naming it, so its state comes from `props["plan"]` or not at all.
_STATE_FROM_EVENT = {"subscribed": "subscribed", "cancelled": "cancelled"}

#: Container keys `_person_dicts` will descend through, and no others. A bare recursive search
#: for the first "id" would be shorter and wrong: a person payload can carry a nested company or
#: workspace member, and picking that id up would link the row to the wrong record. Naming the
#: containers means an unexpected response shape yields no id -- which raises below and retries --
#: instead of yielding a confident wrong one.
_PERSON_CONTAINERS = (
    "data", "person", "people", "createPerson", "updatePerson", "records", "edges", "node",
)

#: Bounds on that walk, so a large or cyclic response cannot spin here.
_WALK_LIMIT = 200
_LIST_LIMIT = 50


def _max_attempts() -> int:
    """Attempts allowed per record (R19.5).

    Read per call rather than bound at import, because Property 29 varies it and an import-time
    constant would make the bound untestable without reloading the module. A missing or
    unparseable value falls back to the documented default rather than raising: refusing to sync
    at all because a knob is mistyped is worse than syncing with the published default. Floored
    at one, since zero attempts would claim the identity and then never call Twenty.
    """
    raw = os.getenv("CRM_SYNC_MAX_ATTEMPTS", "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return _DEFAULT_MAX_ATTEMPTS
    return max(1, value)


def _delay_seconds(attempt: int, *, jitter: bool = True) -> float:
    """Seconds to wait after failed `attempt` (1-based): 1, 2, 4, 8, 16, then 16 thereafter."""
    base = min(float(2 ** max(0, min(int(attempt) - 1, 4))), _MAX_DELAY_SECONDS)
    if not jitter:
        return base
    return base + random.uniform(0.0, base * _JITTER_FRACTION)


def _pause(seconds: float) -> None:
    """The one sleep in this module, named so a test can observe the delays without waiting
    them. Patching `time.sleep` globally would also silence any sleep the libraries under test
    perform; patching this reaches exactly the retry backoff."""
    time.sleep(seconds)


def _normalise(email: Any) -> str:
    """The `crm_links` key: the trimmed, lower-cased address (R19.3).

    `lower()` is applied here and the lowered value is what gets stored, so the written form and
    the key form are the same string and no writer can insert one while looking up the other --
    the reasoning 009's comment sets out at length.
    """
    text = str(email or "").strip()
    if not text:
        raise ValueError("a CRM sync needs a non-blank email address")
    return text.lower()


def _usable(value: Any) -> str | None:
    """A non-blank string, or None. Used for every optional record field, so that a blank name
    is absent rather than an instruction to clear the name already in the CRM."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


# ---------------- Twenty wire shapes ----------------
#
# `call_action` takes a *prepared* body: `run_integration_action` applies
# `integrations._validated_payload` before delegating, so the allow-list stays with the untrusted
# HTTP surface that needs it and a caller building its own body owns the shape it sends. These two
# functions are that body, and they mirror the `twenty` branches of `_validated_payload`.
#
# The mirror is the risk, so it is checked rather than trusted: the example tests assert these
# produce exactly what `_validated_payload` produces for the same input, which turns a future edit
# to one of the two into a test failure instead of a wire-shape drift nobody notices until a
# PATCH silently writes the wrong field.


def _create_body(email: str, name: str | None) -> dict[str, Any]:
    """`twenty/create_person`. `email` is the address **as supplied**, not the lower-cased key:
    the key exists to make uniqueness decidable locally, while this value is what a human reads
    in the CRM, so the original capitalisation is the better thing to store."""
    return {"name": name or "", "emails": {"primaryEmail": email}, "jobTitle": ""}


def _update_body(*, name: str | None = None,
                 subscription_state: str | None = None) -> dict[str, Any]:
    """`twenty/update_person`, carrying only the fields that are present (R19.1, R19.2).

    The email is deliberately not in here. It is the value the person was found or created by,
    so it already holds -- and sending it would rewrite a correctly-capitalised `primaryEmail`
    with whatever case this delivery happened to arrive in.
    """
    body: dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if subscription_state is not None:
        body["subscriptionState"] = subscription_state
    return body


def _person_dicts(body: Any) -> Iterator[dict]:
    """Breadth-first over `_PERSON_CONTAINERS` only, yielding dicts that carry an `id`."""
    queue: list[Any] = [body]
    seen = 0
    while queue and seen < _WALK_LIMIT:
        item = queue.pop(0)
        seen += 1
        if isinstance(item, dict):
            if "id" in item:
                yield item
            for key in _PERSON_CONTAINERS:
                if key in item:
                    queue.append(item[key])
        elif isinstance(item, list):
            queue.extend(item[:_LIST_LIMIT])


def _person_id(body: Any) -> str | None:
    """The person id in a Twenty response, or None if the shape carries none.

    Twenty's REST envelope is a deployment fact this repository cannot assert -- the live
    instance is the only thing that settles whether a found person arrives under
    `data.people[0]` or somewhere else -- so this reads tolerantly across the shapes Twenty is
    documented to use and returns None rather than guessing. None raises in the caller, which
    retries and then dead-letters, so an unrecognised envelope is a recorded failure and never a
    duplicate person.
    """
    for candidate in _person_dicts(body):
        value = candidate.get("id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _find_person(email_lower: str) -> str | None:
    """The one-time reconciliation lookup (design §13), filtered on the lower-cased address.

    Lower-cased because that is the key everything else in this feature uses, so the lookup is
    deterministic across deliveries of the same address in different capitalisation. Whether
    Twenty's `[eq]` filter is itself case-sensitive is a deployment fact: if it is, a person who
    predates this feature and is stored capitalised will not be found here and will be created a
    second time. That is bounded to pre-existing records and cannot affect R19.4 going forward,
    because uniqueness is decided by the `crm_links` primary key and not by this call.
    """
    _status, body = call_action("twenty", "find_person", path_params={"email": email_lower})
    return _person_id(body)


def _create_person(email: str, name: str | None) -> str:
    _status, body = call_action("twenty", "create_person",
                               payload=_create_body(email, name))
    person_id = _person_id(body)
    if person_id is None:
        # Raised rather than returned, so the attempt counts as a failure and retries. A created
        # person whose id we failed to read is the one case that could duplicate, so the next
        # attempt's `find_person` is what recovers it -- which is why the id is stored the moment
        # it is known, below.
        raise RuntimeError("twenty/create_person returned no person id")
    return person_id


# ---------------- the unit of work ----------------

def _attempt(email: str, email_lower: str, name: str | None,
             subscription_state: str | None) -> None:
    """One attempt at the whole sync. Raises on any failure; `sync_person` owns the retry."""
    row = one("SELECT twenty_person_id, state FROM crm_links WHERE email_lower = %s",
              (email_lower,))
    if row is None:  # pragma: no cover - the claim above guarantees the row
        raise RuntimeError("crm_links row is missing for a claimed email")

    person_id = _usable(row.get("twenty_person_id"))
    created = False
    if person_id is None:
        person_id = _find_person(email_lower)
        if person_id is None:
            person_id = _create_person(email, name)
            created = True
        # Stored before the PATCH, and that order is load bearing. If the id were written only
        # after a successful update, a PATCH that failed would lose it and the next attempt would
        # create a second Twenty person -- the duplicate R19.4 forbids, introduced by the retry
        # that exists to prevent data loss.
        #
        # `synced_at` is deliberately not set here, only in `sync_person`'s success branch. The
        # design's step 2 stores the id and the state and says nothing about the timestamp, and
        # that is the right reading: a row whose id is known but whose field write then failed
        # has not synced, and an admin looking at an exhausted record should not find a
        # completion time on it.
        q("""UPDATE crm_links SET twenty_person_id = %s, state = 'linked'
             WHERE email_lower = %s""", (person_id, email_lower))

    # `created` already carried the name in its POST body, so re-sending it would be a second
    # write of a value Twenty just stored. An empty body is skipped rather than sent: a PATCH
    # carrying nothing is the inert write `_validated_payload` refuses with a 422, and there is
    # no reason to make the round trip to be told so.
    body = _update_body(name=None if created else name,
                        subscription_state=subscription_state)
    if body:
        call_action("twenty", "update_person",
                    path_params={"person_id": person_id}, payload=body)


def _failure_text(exc: BaseException) -> str:
    """Text for `crm_links.last_error`, carrying no payload value and no credential.

    `call_action` guarantees its `HTTPException.detail` names only a provider, a status number or
    an exception type name -- no response body, header, URL or credential -- so that detail is
    safe to keep and is the only thing here that says *why* a sync failed. Anything else
    contributes its type name only, following `main.py._dispatch_error`: a database or parsing
    error's message can quote the data that caused it, and this column is read on an admin page.
    `safe.scrub` is applied over the result regardless, as the belt to that braces.
    """
    if isinstance(exc, HTTPException):
        return safe.scrub(str(exc.detail))[:500]
    return safe.scrub("CRM sync attempt failed. (" + type(exc).__name__ + ")")[:500]


def _dead_letter(email_lower: str, name: str | None, subscription_state: str | None,
                 message: str) -> None:
    """One dead-letter row for an exhausted record (R19.6).

    Written through `ingest.dead_letter` rather than with an INSERT of its own, for the reason
    `main.py` gives for reusing `affiliates._defer`: one writer per table is how two writers come
    not to disagree. It takes raw bytes and derives the row's `event_name` from the envelope's
    `event` key, so the synthesised envelope below is what labels the row for an admin.
    """
    envelope = {
        "event": DEAD_LETTER_REASON,
        "email": email_lower,
        "props": {"name": name, "subscription_state": subscription_state,
                  "last_error": message},
    }
    ingest.dead_letter(json.dumps(envelope).encode("utf-8"), DEAD_LETTER_REASON)


def sync_person(email: str, *, name: str | None = None,
                subscription_state: str | None = None) -> str:
    """Sync one person into Twenty. Returns the row's final state: `linked` or `failed`.

    **The claim comes first** (R19.3, R19.4). `INSERT ... ON CONFLICT DO NOTHING RETURNING` either
    creates the row or tells us it was already there, and which of the two happened is decided
    once by PostgreSQL rather than by the order two deliveries reach Twenty. Everything after
    this point operates on a row that exists, so the remote lookup is a reconciliation and never
    the thing establishing uniqueness.

    **`attempts` is assigned, not incremented.** Property 29 requires the recorded attempt count
    for a record never to exceed `CRM_SYNC_MAX_ATTEMPTS`, and an increment would break that the
    second time an address is synced: five attempts spent on an outage last week plus one today
    would record six. Assigning the count this call used keeps the bound structural rather than
    something to hope about. The cost is that the column reports the last call's attempts rather
    than a lifetime total, which is what an admin looking at a stuck record wants anyway.

    **A `failed` row is retried by a later event.** `failed` is the recorded final outcome of
    *that* call, not a permanent refusal: a profile change arriving after an outage has cleared
    should reach the CRM, and the dead-letter row already preserves the earlier exhaustion. The
    alternative -- treating `failed` as terminal -- would mean one bad afternoon silently
    stopping a person's record from ever updating again.
    """
    email_text = str(email or "").strip()
    email_lower = _normalise(email_text)
    name = _usable(name)
    subscription_state = _usable(subscription_state)

    claimed_now = one("""INSERT INTO crm_links (email_lower) VALUES (%s)
                         ON CONFLICT DO NOTHING RETURNING email_lower""",
                      (email_lower,)) is not None
    log.debug("crm claim: email_lower=%r new=%s", email_lower, claimed_now)

    allowed = _max_attempts()
    for attempt in range(1, allowed + 1):
        try:
            _attempt(email_text, email_lower, name, subscription_state)
        except Exception as exc:  # noqa: BLE001 - every failure is bounded-retried, then recorded
            message = _failure_text(exc)
            if attempt >= allowed:
                q("""UPDATE crm_links SET state = 'failed', attempts = %s, last_error = %s
                     WHERE email_lower = %s""", (attempt, message, email_lower))
                _dead_letter(email_lower, name, subscription_state, message)
                log.warning("crm sync exhausted after %s attempts: email_lower=%r",
                            attempt, email_lower)
                return "failed"
            q("UPDATE crm_links SET attempts = %s, last_error = %s WHERE email_lower = %s",
              (attempt, message, email_lower))
            _pause(_delay_seconds(attempt))
        else:
            q("""UPDATE crm_links SET state = 'linked', attempts = %s, last_error = NULL,
                                      synced_at = now()
                 WHERE email_lower = %s""", (attempt, email_lower))
            return "linked"
    raise AssertionError("unreachable: the loop returns on success and on exhaustion")


# ---------------- the dispatch entry point ----------------

def _name_of(props: dict) -> str | None:
    """The person's name, when the bridge sent one.

    R19.1 describes a profile change "carrying name and email", but no event in R2.1-R2.2 declares
    a `name` prop -- the same vocabulary gap `main.py`'s dispatch table documents for the missing
    "profile change" event name. So the name is read if it is there and omitted if it is not,
    rather than synthesised from the address: a PATCH that set `name` to the local part of an
    email would overwrite a real name in the CRM with a worse one.
    """
    return _usable(props.get("name"))


def _subscription_state_of(event: str, props: dict) -> str | None:
    """The subscription state a CRM event announces (R19.2).

    `subscribed` and `cancelled` *are* states, so the event name is the value. `plan_changed` is
    not -- it says a state changed without naming it -- so its value is the new plan, and nothing
    at all when the delivery carried no plan. Writing the string "plan_changed" into a
    subscription-state field would be recording an event name where a state belongs.
    """
    if event in _STATE_FROM_EVENT:
        return _STATE_FROM_EVENT[event]
    if event == "plan_changed":
        return _usable(props.get("plan"))
    return None


def enqueue(payload: dict) -> dict:
    """Queue one CRM sync. Called by `main.py`'s dispatch table; returns the job row.

    `max_attempts=1`, because the retry policy R19.5 specifies lives in `sync_person` and two
    retry layers would multiply rather than compose: five job attempts over five record attempts
    is twenty-five calls to Twenty for one profile change, and the job queue's minutes-scale
    backoff would re-run a record this module has already marked `failed` and dead-lettered.
    The bound R19.5 names is per record, so the record is where it is enforced.

    The `event_id` becomes the idempotency key when there is one, so a replayed event queues no
    second sync. R3.2 already stops a duplicate delivery before dispatch, which makes this the
    belt to that braces -- it matters for a replay driven from Event_Store rather than from the
    bridge, where the de-duplicating INSERT is not in the path.
    """
    props = payload.get("props")
    props = props if isinstance(props, dict) else {}
    event = str(payload.get("event") or "").strip()
    email = str(payload.get("email") or "").strip()
    if not email:
        raise ValueError("a CRM sync needs an email address")

    event_id = _usable(payload.get("event_id"))
    return jobs.enqueue(
        JOB_KIND,
        {
            "email": email,
            "name": _name_of(props),
            "subscription_state": _subscription_state_of(event, props),
        },
        idempotency_key=(JOB_KIND + ":" + event_id) if event_id else None,
        max_attempts=1,
    )


@jobs.handler(JOB_KIND)
def run_crm_sync(job: dict) -> dict:
    """Run one queued sync.

    An exhausted record returns `{"state": "failed"}` rather than raising. Raising would mark the
    job failed and surface it on /admin/jobs, which reads like the right thing until you notice
    the outcome is already recorded twice -- `crm_links.state` and an `ingest_dead_letters` row,
    which is exactly what R19.5 and R19.6 ask for. A third record carrying no new information,
    on a queue whose failures mean "this needs re-running", would misfile a record that must not
    be re-run automatically.
    """
    payload = job.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    state = sync_person(payload.get("email"),
                        name=payload.get("name"),
                        subscription_state=payload.get("subscription_state"))
    return {"state": state, "email_lower": _normalise(payload.get("email"))}
