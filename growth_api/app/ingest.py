"""Event_Ingest: the payload contract behind `POST /events`.

Requirements 2.1-2.8, 3.1 and 3.6. Everything the route does *after* the signature check lives
here, so the contract can be tested without an HTTP client and `main.py` stays a router.

**Signature verification stays in `main.py` and this module never sees the signature.** The route
reads the raw body, digests those exact bytes and compares -- the only correct order. Moving the
check here would mean handing this module a parsed object and a header, and the digest would then
be taken over bytes this module re-serialised rather than over the bytes that were signed.

### What this module does and does not write

`ingest()` touches no database. It validates, normalises and returns an `Accepted`; the Event_Store
insert belongs to the route (task 5.2), because the single
`INSERT ... ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING RETURNING id` is what
tells the caller in one round trip both that the row is durable (R1.4) and whether it was new
(R3.2). That is also why `Accepted.duplicate` is False on everything this module returns: the
duplicate answer does not exist until the insert runs, and the caller sets it with
`dataclasses.replace(accepted, duplicate=True)`. A separate existence check here would be a second
round trip and a race.

`dead_letter()` is the one writer, and it is deliberately a separate function the *caller* invokes
on a `Rejected` (R3.6). Writing the row inside `ingest()` would mean a caller that also writes one
produces two rows for one rejection, and "exactly one dead-letter row" is the assertion the
rejected-payload property makes.

### Why a rejection reason is a closed vocabulary

`Rejected` carries a `Reason` member and nothing else. Its message is the reason string, so a 422
body built from it cannot contain a fragment of the payload, a currency value or a stack frame --
the same non-disclosure guarantee `safe.py` provides for product failures, enforced here by having
no free-form text to pass. `ingest_dead_letters.reason` holds no CHECK on purpose (see
`007_saas_ingest.sql`): the vocabulary lives here, and a copy in SQL would fail *closed*, refusing
to record a rejection whose reason it had not anticipated.

### Readings this module had to pick, and why

* **Oversized bodies are 413, not 422.** The design's `Rejected` sketch notes "422 only" while its
  error table gives 413 for a body over 64 KiB. The table wins: a status that never varies would
  not need to be carried on the exception at all, and 413 is the honest answer to a body the
  2000 ms promise of R1.4 was never made for.
* **A missing `source_ts` is not a rejection.** The envelope table marks it required, but the fixed
  validation order names only `event`, `email` and `event_id` in its shape step, and the error
  table's 422 row lists exactly those three. An unparseable or absent `source_ts` therefore lands
  as NULL -- the delivery-lag measure (R5.6) loses one observation, which is cheaper than dropping
  a real payment event over a timestamp format.
* **Required props are the envelope table's "Required" column, minus the fields whose criteria say
  "accept" rather than "require".** `payment_succeeded` (R2.3) and `refunded` (R2.4) are explicit.
  `referral_linked` is here because R2.6 requires the relationship's parties and creation timestamp
  to be *recorded*, and `linking.record_relationship` cannot record a relationship with no parties.
  `trial_started`, `trial_ended` and `last_active` are **not** here: R21.5 and R21.6 say Event_Ingest
  shall *accept* those timestamps, and rejecting a trial event for a missing timestamp would be a
  stricter contract than any acceptance criterion asks for. `props.ref_code` is likewise recorded
  and not required -- the envelope marks it optional, and R2.6's "record the referral code" is
  satisfied by props round-tripping into Event_Store.
* **"Missing" means "no usable value".** Absent, null, blank and wrong-typed all produce the same
  `missing_<field>` reason, because a present-but-empty field is not a different operational fact
  from an absent one and a reason per (field, failure kind) pair would double a vocabulary that an
  admin reads.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from . import money
from .db import q

#: Largest body Event_Ingest will parse, in bytes. 64 KiB exactly, which is the size R1.4 bounds
#: its commit-before-response and 2000 ms promises to.
MAX_BODY = 65536

#: The twelve event names Event_Ingest recognises: the five that already existed with unchanged
#: meaning (R2.1) and the seven this feature adds (R2.2). Membership decides *dispatch*, never
#: acceptance -- an unknown name is parked (R2.7), which is the asymmetry documented in `ingest()`.
EVENT_NAMES: frozenset[str] = frozenset({
    "signed_up", "backtest_run", "paper_deployed", "subscribed", "cancelled",   # R2.1
    "payment_succeeded", "refunded", "trial_started", "trial_ended",            # R2.2
    "referral_linked", "plan_changed", "last_active",
})

#: The pseudo-field standing for a Money_Amount: `props.amount_minor` scaled by `props.currency`,
#: read by `money_of()`. Named as one field because R2.3 requires one value, and because the pair
#: fails as a pair -- a minor-unit count with no currency is not an amount.
MONEY_AMOUNT = "amount"

#: Per-event required props. Keyed by event name; an event absent from this table requires none.
REQUIRED_PROPS: dict[str, tuple[str, ...]] = {
    # R2.3: a payment identifier, a Money_Amount, a plan identifier and a payment timestamp.
    "payment_succeeded": ("payment_id", MONEY_AMOUNT, "plan", "paid_at"),
    # R2.4: the refunded payment's identifier and a refund timestamp.
    "refunded": ("payment_id", "refunded_at"),
    # R2.6: the relationship's two parties and its creation timestamp, which is also what decides
    # the late-relationship sweep (R3.5) and the flagged-commission case (R10.4).
    "referral_linked": ("referrer_account_id", "referred_account_id", "relationship_created_at"),
}

#: Reserved `props` key carrying the source-row facts the Event_Id digest is taken over. See
#: `_expected_event_id()` for why verification is conditional on it.
SOURCE_FACTS_KEY = "_src"

#: The five facts, in digest order: schema, table, primary key, operation, row-change timestamp.
SOURCE_FACTS: tuple[str, ...] = ("schema", "table", "pk", "op", "changed_at")


class Reason(str, Enum):
    """Closed vocabulary of rejection reasons, written to `ingest_dead_letters.reason` (R3.6).

    One member per way a payload can fail, and no member for a condition that is not a failure:
    an unknown event name and a duplicate Event_Id are both accepted, so neither appears here.
    """

    #: Body over MAX_BODY bytes. Carries status 413 -- the one non-422 in this vocabulary.
    TOO_LARGE = "too_large"
    #: Not JSON, or JSON that is not an event envelope: a non-object body, or non-object `props`.
    MALFORMED_JSON = "malformed_json"
    MISSING_EVENT = "missing_event"
    MISSING_EMAIL = "missing_email"
    MISSING_EVENT_ID = "missing_event_id"
    #: Currency absent where an amount is required, or not a code in the ISO 4217 table (R2.8).
    BAD_CURRENCY = "bad_currency"
    # One per required prop, named missing_<field>. The mapping below is built from REQUIRED_PROPS
    # by value lookup, so a field added there without a member here fails at import.
    MISSING_PAYMENT_ID = "missing_payment_id"
    MISSING_AMOUNT = "missing_amount"
    MISSING_PLAN = "missing_plan"
    MISSING_PAID_AT = "missing_paid_at"
    MISSING_REFUNDED_AT = "missing_refunded_at"
    MISSING_REFERRER_ACCOUNT_ID = "missing_referrer_account_id"
    MISSING_REFERRED_ACCOUNT_ID = "missing_referred_account_id"
    MISSING_RELATIONSHIP_CREATED_AT = "missing_relationship_created_at"


#: How each required prop is read. Three kinds, because three checks are all the envelope needs:
#: text that is not blank, a timestamp that parses, and the Money_Amount pair.
_FIELD_KINDS: dict[str, str] = {
    "payment_id": "text",
    "plan": "text",
    "referrer_account_id": "text",
    "referred_account_id": "text",
    MONEY_AMOUNT: "money",
    "paid_at": "time",
    "refunded_at": "time",
    "relationship_created_at": "time",
}

#: Every required field, and the reason its absence produces. Built rather than written out, so
#: the vocabulary and the required table cannot drift: `Reason("missing_foo")` raises ValueError at
#: import if a field was added to REQUIRED_PROPS without its member above. An import failure is the
#: right failure here -- the alternative is a KeyError raised per request, on the unhappy path.
_MISSING_REASONS: dict[str, Reason] = {
    field: Reason("missing_" + field)
    for fields in REQUIRED_PROPS.values()
    for field in fields
}

_unclassified = set(_MISSING_REASONS) - set(_FIELD_KINDS)
if _unclassified:  # pragma: no cover - import-time guard against an incomplete edit
    raise RuntimeError(
        "ingest.REQUIRED_PROPS names fields with no reader in _FIELD_KINDS: "
        + ", ".join(sorted(_unclassified))
    )

#: Fractional seconds beyond microsecond resolution, which `datetime.fromisoformat` refuses.
#: PostgreSQL renders at most six digits, but a nanosecond-precision producer is not a reason to
#: reject a real payment, so the excess is trimmed rather than failed on.
_SUB_MICRO = re.compile(r"(\.\d{6})\d+")

#: Longest event name copied into the dead-letter row's `event_name` column. The full body is in
#: the `body` column beside it, so a 40 KiB "name" has nowhere useful to go.
_MAX_EVENT_NAME = 200


@dataclass(frozen=True, slots=True)
class Accepted:
    """A payload that passed the contract, normalised for the Event_Store insert.

    Frozen for the same reason `Money` is: a record of what arrived should not be rewritable by the
    code that is about to act on it. `dataclasses.replace` is how the caller fills `duplicate`
    after its insert reports whether the row was new.
    """

    event_id: str                   #: As supplied (R3.1). Never rewritten -- see `id_mismatch`.
    event: str                      #: As supplied; may be outside EVENT_NAMES (R2.7).
    email: str                      #: Lower-cased, which is the form Event_Store holds.
    props: dict                     #: The payload's props, unaltered, so every field round-trips.
    duplicate: bool                 #: True when the Event_Id was already present. Set by the
                                    #: caller's insert, never by `ingest()`.
    id_mismatch: bool = False       #: True when the recomputed digest differs from `event_id`.
    source_ts: datetime | None = None   #: The SaaS row timestamp, for the delivery lag (R5.6).


class Rejected(Exception):
    """A payload Event_Ingest refuses, carrying the HTTP status and the reason to record.

    401 never reaches here: a signature failure is settled in `main.py` and writes nothing at all,
    because a dead-letter row written by an unauthenticated request would turn the table an admin
    reads into an unauthenticated write endpoint.
    """

    def __init__(self, status: int, reason: Reason) -> None:
        # The message is the reason value and nothing else. Whatever renders this exception --
        # a log line, a 422 body -- therefore cannot leak a byte of the payload through it.
        super().__init__(reason.value)
        self.status = status
        self.reason = reason


# ---------------------------------------------------------------------------------------------
# Reading untrusted values
# ---------------------------------------------------------------------------------------------

def _usable_text(value: object) -> str | None:
    """The value as non-blank text, or None when it cannot serve as an identifier.

    Absent, null, blank and wrong-typed collapse to None deliberately: `""`, `"   "`, `None` and
    `[]` are all "this field carries no identifier", and the rejection reason an admin reads says
    exactly that.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _usable_time(value: object) -> datetime | None:
    """The value as a datetime, or None when it is not an RFC 3339 timestamp.

    Returned rather than written back into `props`: the payload's own text is what Event_Store
    stores, so that every supplied field round-trips out of it unchanged.
    """
    text = _usable_text(value)
    if text is None:
        return None
    try:
        return datetime.fromisoformat(_SUB_MICRO.sub(r"\1", text))
    except ValueError:
        return None


def money_of(props: Mapping[str, object]) -> money.Money | None:
    """The payload's Money_Amount, or None when props carries no usable one.

    The single place the amount is read, so the commission dispatch and this module's own required
    -field check cannot disagree about what counts as an amount. `amount_minor` must be an integer:
    the envelope says never a float, because a float cannot represent 0.07 exactly and a rounding
    step introduced at the edge of the system is a rounding step nobody owns.

    **LEGACY BRANCH (task 5.3), and the condition for deleting it.** `props.amount_inr` is the
    pre-feature payload shape: a rupee value with no `currency` key, because the currency was
    carried in the field name. It is read only when `amount_minor` is absent, so a payload
    sending both is governed by the new shape and the two can never disagree.

    This branch is what lets the ingest change deploy *before* the SaaS triggers are switched
    to the new envelope. Without it there is a window in which every live payment 422s, which
    is the one deployment order this feature cannot take.

    REMOVAL CONDITION: delete `_legacy_inr`, this paragraph and the matching clause in
    `_check_currency` once `growth_os.build_event` emits `amount_minor` and `currency` for
    every payment and no `amount_inr` has appeared in `product_events` for a full release.
    `tests/test_growth.py` posts `amount_inr` throughout and is what keeps this branch honest.
    """
    minor = props.get("amount_minor")
    if not isinstance(minor, bool) and isinstance(minor, int):
        try:
            return money.Money(minor, props.get("currency"))  # type: ignore[arg-type]
        except (money.BadCurrency, TypeError):
            return None
    return _legacy_inr(props.get("amount_inr"))


def _legacy_inr(value: object) -> money.Money | None:
    """The pre-feature `props.amount_inr` rupee value as a Money, or None (task 5.3).

    A float is routed through `str` rather than straight into `Decimal`, which is the same
    distinction `money._finite` enforces: `Decimal(2499.5)` carries binary noise into a
    commission, while `Decimal("2499.5")` is the number the payload actually wrote.

    A bool is refused before the int check, because `isinstance(True, int)` is True and a
    `True` amount would otherwise book one rupee.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        value = str(value)
    if not isinstance(value, (int, str)):
        return None
    try:
        return money.from_major(value, "INR")
    except (ArithmeticError, ValueError, TypeError):
        return None


def time_of(value: object) -> datetime | None:
    """The payload's timestamp for one prop, or None when it is not an RFC 3339 timestamp.

    The public reader the dispatch needs. `on_payment` takes a `datetime` for `paid_at`, and the
    value validation already parsed is sitting right here -- so the route reads it through this
    rather than parsing `props["paid_at"]` a second time. Two parsers for one format is how the
    sub-microsecond trim above comes to be applied on one path and not the other, and the one that
    forgets it rejects a timestamp the other accepted.

    Takes the value rather than the mapping, unlike `money_of`: a Money_Amount is a pair of props
    that fails as a pair, while a timestamp is one field and the caller knows which.
    """
    return _usable_time(value)


def _usable(field: str, props: Mapping[str, object]) -> object | None:
    """Read one required field by its kind. None means "no usable value", whatever the cause."""
    kind = _FIELD_KINDS[field]
    if kind == "money":
        return money_of(props)
    if kind == "time":
        return _usable_time(props.get(field))
    return _usable_text(props.get(field))


# ---------------------------------------------------------------------------------------------
# Event_Id verification
# ---------------------------------------------------------------------------------------------

def _concat_ws(sep: str, *values: str | int | None) -> str:
    """PostgreSQL `concat_ws` semantics: skip NULL arguments, join the rest.

    Skipping rather than rendering an empty slot is the part that matters -- `concat_ws(':', 'a',
    NULL, 'b')` is `'a:b'` and not `'a::b'`, and a Python reimplementation that joined blanks would
    compute a different digest for every row with a NULL fact.

    Only text and integers are accepted. A bool is refused because PostgreSQL writes it `t` and
    Python writes it `True`; a float and a datetime because their text forms differ between the two
    languages in ways that would silently shift the digest. The caller supplies the exact text the
    trigger digested.
    """
    parts: list[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise TypeError(
                "an Event_Id fact must be text, an integer or None, not "
                + type(value).__name__
            )
        parts.append(str(value))
    return sep.join(parts)


def derive_event_id(
    schema: str | None,
    table: str | None,
    pk: str | int | None,
    op: str | None,
    changed_at: str | None,
) -> str:
    """The deterministic Event_Id for one source row change (R3.1).

    The Python twin of the Webhook_Bridge trigger's

        encode(digest(concat_ws(':', TG_TABLE_SCHEMA, TG_TABLE_NAME, <pk>, TG_OP, <ts>), 'sha256'), 'hex')

    and the same function Backfill uses to derive the id a delivered change already carries, which
    is what makes re-running Backfill over a range leave the Event_Store row count unchanged (R5.2)
    with no deduplication rule of its own.
    """
    joined = _concat_ws(":", schema, table, pk, op, changed_at)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _fact_text(value: object) -> str | None:
    """One source-row fact as text. An integer primary key is text in the digest."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    return _usable_text(value)


def _expected_event_id(props: Mapping[str, object]) -> str | None:
    """The Event_Id the payload's own source facts imply, or None when they are not all there.

    Verification is conditional, and that is forced by the envelope: the digest is taken over
    `(schema, table, primary key, operation, row timestamp)`, and the documented envelope has no
    field carrying any of them. Until `build_event` sends them -- under the reserved `props._src`
    key this reads -- there is nothing to recompute from, and a digest over *some* of the facts
    would differ from the real one on every delivery, flagging every row and so flagging nothing.
    None therefore means "unverifiable", which is not the same as "verified equal".
    """
    facts = props.get(SOURCE_FACTS_KEY)
    if not isinstance(facts, Mapping):
        return None
    values = [_fact_text(facts.get(name)) for name in SOURCE_FACTS]
    if any(value is None for value in values):
        return None
    return derive_event_id(*values)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------------------------
# The contract
# ---------------------------------------------------------------------------------------------

def _parse(raw: bytes) -> object:
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise Rejected(422, Reason.MALFORMED_JSON) from exc


def _check_currency(props: Mapping[str, object], required: tuple[str, ...]) -> None:
    """R2.8, both halves: a currency that is present must be a real code, and an event that needs
    an amount must carry one.

    `money.parse_currency` is the whole test, with no normalisation: membership in the ISO 4217
    table is what makes a code valid, and every key in that table is three uppercase ASCII letters,
    so membership implies the shape. Repairing `"inr"` here would make Event_Ingest accept codes
    the rest of the money path refuses.

    This step precedes the per-event fields on purpose: a `payment_succeeded` carrying both a
    nonsense currency and no plan is rejected for the currency, so the reason an admin reads names
    the condition R2.8 is about rather than whichever field happened to be checked first.

    Task 5.3's legacy branch belongs in the second half: `props.amount_inr` carries its currency in
    its name, so a legacy payload has no `currency` key and must not be refused for the absence.
    """
    if "currency" in props:
        try:
            money.parse_currency(props["currency"])  # type: ignore[arg-type]
        except money.BadCurrency as exc:
            raise Rejected(422, Reason.BAD_CURRENCY) from exc
        return
    if MONEY_AMOUNT in required and props.get("amount_inr") is None:
        # LEGACY (task 5.3): a pre-feature payload carries its currency in the field name
        # `amount_inr` and sends no `currency` key, so refusing it for that absence would 422
        # every live payment until the SaaS triggers are switched. Removed with `_legacy_inr`.
        raise Rejected(422, Reason.BAD_CURRENCY)


def ingest(raw: bytes, parsed: Mapping[str, object] | None = None) -> Accepted:
    """Validate and normalise one delivery. Returns an `Accepted`; raises `Rejected`.

    The order below is fixed, and both boundaries in it are deliberate:

    1. **Size, before parsing.** A body over `MAX_BODY` never costs a JSON parse, which is why this
       function parses `raw` itself rather than taking a dict a caller already parsed. A body that
       is both oversized and malformed is rejected for its size.
    2. **Shape**: `event`, `email` and `event_id` present (R3.1).
    3. **Currency** (R2.8), before the per-event fields, so a bad currency gets its own reason.
    4. **Per-event required fields** (R2.3, R2.4, R2.6).
    5. **Unknown event name: accepted and parked** (R2.7). No branch implements this -- an unknown
       name simply has no required fields and falls through to the return. That asymmetry with step
       2 is the point: a malformed payload is a bridge defect, while an unknown name is how
       SaaS_Platform adds an event *before* Growth_OS knows about it, and dropping those loses
       history for no safety gain. The caller answers 202 and dispatches nothing.

    `parsed` exists for a caller that already holds the object and the bytes it came from -- the
    Backfill path, which builds payloads in memory. The HTTP route passes `raw` alone.
    """
    body_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)

    # 1. Size. Strictly greater: R1.4 promises to accept a payload "of at most 64 kibibytes".
    if len(body_bytes) > MAX_BODY:
        raise Rejected(413, Reason.TOO_LARGE)

    body = _parse(body_bytes) if parsed is None else parsed
    if not isinstance(body, Mapping):
        raise Rejected(422, Reason.MALFORMED_JSON)

    # 2. Shape. Checked in the order the error table lists the three fields.
    event = _usable_text(body.get("event"))
    if event is None:
        raise Rejected(422, Reason.MISSING_EVENT)
    email = _usable_text(body.get("email"))
    if email is None:
        raise Rejected(422, Reason.MISSING_EMAIL)
    event_id = _usable_text(body.get("event_id"))
    if event_id is None:
        raise Rejected(422, Reason.MISSING_EVENT_ID)

    # An absent props is an empty one, which is the shape four of the twelve events legitimately
    # have. A props that is present but not an object is a malformed envelope, not an empty one:
    # silently treating `"props": "pay_1"` as `{}` would record a row that lost a field the bridge
    # sent, and R2.5's "record each supplied value" is exactly what that would break.
    supplied = body.get("props")
    if supplied is None:
        supplied = {}
    if not isinstance(supplied, Mapping):
        raise Rejected(422, Reason.MALFORMED_JSON)
    # A shallow copy: `Accepted` is frozen, and a props that the payload object can still mutate
    # out from under the dispatch would make that frozen-ness decorative.
    props = dict(supplied)

    required = REQUIRED_PROPS.get(event, ())

    # 3. Currency, then 4. per-event fields.
    _check_currency(props, required)
    for field in required:
        if _usable(field, props) is None:
            raise Rejected(422, _MISSING_REASONS[field])

    # 5. An unknown name needs no branch. What is left is the Event_Id decision, which is never a
    # rejection: on a mismatch the event is accepted and the flag is set (R3.1 as recorded by
    # `product_events.id_mismatch`). The unique index and `uq_commissions_live_payment` already
    # hold the money invariant, so a drifted id cannot double-pay, while rejecting would discard a
    # real payment over a formatting difference between two repositories. The flag makes the drift
    # visible on the reconciliation page instead of silent.
    expected = _expected_event_id(props)
    return Accepted(
        event_id=event_id,
        event=event,
        email=email.lower(),
        props=props,
        duplicate=False,
        id_mismatch=expected is not None and expected != event_id,
        source_ts=_usable_time(body.get("source_ts")),
    )


# ---------------------------------------------------------------------------------------------
# Dead-letter store (R3.6)
# ---------------------------------------------------------------------------------------------

def _body_text(raw: bytes) -> str:
    """The payload as text a TEXT column can hold: truncated to MAX_BODY, NULs replaced.

    The truncation is where "one dead-letter row recording the size, body truncated" lands for an
    oversized body. NUL replacement is not cosmetic: PostgreSQL rejects `\\x00` in a TEXT value, so
    one binary byte in a rejected body would make this insert raise and lose the very record R3.6
    exists to keep.
    """
    text = bytes(raw)[:MAX_BODY].decode("utf-8", "replace")
    return text.replace("\x00", "\ufffd")


def _event_name_of(raw: bytes) -> str | None:
    """Best-effort event name for the dead-letter row. None when the body carries none.

    Best-effort because the rejections this serves include "the body is not JSON". It never raises:
    failing to label a dead-letter row is not a reason to fail to write it.
    """
    try:
        body = json.loads(bytes(raw)[:MAX_BODY])
    except Exception:
        return None
    if not isinstance(body, Mapping):
        return None
    name = _usable_text(body.get("event"))
    return name[:_MAX_EVENT_NAME] if name else None


def dead_letter(raw: bytes, reason: str) -> None:
    """Record a rejected payload and its reason for an admin to read (R3.6).

    Called by the route on a `Rejected`, once, for every rejection *except* a signature failure.

    `reason` is normalised through `.value` rather than `str()`, because `str()` on a `(str, Enum)`
    member renders `Reason.TOO_LARGE` and the column is read by a person. An unrecognised reason
    string is stored as given rather than refused: losing the record of a bad payload is worse than
    storing a reason this module did not anticipate, which is the same reason the column carries no
    CHECK.

    A database failure here propagates. The alternative -- swallowing it so the 422 still reaches
    the bridge -- would turn R3.6 into a promise that quietly does not hold.
    """
    text = reason.value if isinstance(reason, Reason) else str(reason)
    q(
        "INSERT INTO ingest_dead_letters (reason, event_name, body) VALUES (%s,%s,%s)",
        (text, _event_name_of(raw), _body_text(raw)),
    )
