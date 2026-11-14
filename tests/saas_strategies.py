"""Hypothesis strategies for the Event_Ingest and Email_Mask properties (spec task 5.4).

Not a test module. These strategies exist so that Properties 1-5 and 16 generate over the whole
documented envelope rather than over the one happy payload a hand-written example reaches for.
`tests/money_strategies.py` holds the Money_Amount half and is imported rather than restated: a
second currency table here would drift from the first, and a payload strategy that drew only INR
would make the multi-currency half of Property 3 and Property 4 decorative.

Requirements 2.3, 2.4 and 17.2.

### What `event_payload()` generates, and why it is that wide

`ingest.py` collapses absent, null, blank and wrong-typed into one `missing_<field>` answer. That
collapse is a design decision, not an accident, so the strategy has to be able to produce all four
*separately* -- a generator that only omitted fields would pass every test the collapse could get
wrong. Each field therefore draws one of five fates (`FATES`), and `damaged_payload()` reports
which fields it damaged so a property can check the reason against the field rather than against
the fate.

### What `email()` is for

`mask_email` is total and almost never returns its input; the exception is the family that already
*is* a mask, `"a*****@vyomquant.in"`, whose local part is `local[:1] + REPLACEMENT`. That family is
reachable here by construction (`self_masking_emails()`) rather than by luck, because a strategy
that could not reach it would let Property 16 pass while stating a bound it had never tested at its
one fixed point. The other shapes the design names -- unicode, quoted local parts, several `"@"`,
a local part that is a run of the replacement character, a single-character local part, `""` and
`None` -- are each a named branch below for the same reason.

One correction to the design's wording, which calls those shapes "each a way `mask_email` can
return its input": only the already-masked family does. `""` and `None` return the bare
`REPLACEMENT`, which is not the input. They are generated because they are the degenerate paths,
not because the output echoes them.

### Three places the design's envelope table and `ingest.py` disagree

The field tables below follow the design's envelope table for *what fields exist* and
`ingest.REQUIRED_PROPS` for *what is required*, because only the second one is what the code does.
Where they differ the difference is recorded here rather than resolved silently:

1. **`source_ts`** is marked required on every payload by the envelope table, and is optional in
   `ingest.py` -- an unparseable or absent value lands as NULL and costs the delivery-lag measure
   one observation (R5.6). `ingest.py` documents the reading and the design's own error table
   agrees with it, listing only `event`, `email` and `event_id` under 422. So `valid_payload()`
   treats `source_ts` as optional; a payload without it is accepted today.
2. **`props.trial_start`, `props.trial_end` and `props.last_active_at`** are listed against
   `trial_started`, `trial_ended` and `last_active` in the table's "Required" column, and are
   absent from `REQUIRED_PROPS`: R21.5 and R21.6 say Event_Ingest shall *accept* those timestamps.
   `TABLE_FIELDS` therefore associates them with those events, and nothing here requires them.
3. **`props._src`** -- the reserved key carrying the five source-row facts the Event_Id digest is
   taken over -- is read by `ingest._expected_event_id` and appears nowhere in the envelope table.
   `source_facts_props()` generates it so the digest path is reachable at all.

Two smaller ones: the table marks `props.ref_code` optional on `signed_up` only, while R2.6 names
the referral code among what a `referral_linked` event records, so it is associated with both; and
the table's `props.currency` row reads as if the code were only checked on `payment_succeeded`,
while `_check_currency` refuses a bad code on any event, which is what R2.8 actually says.
"""
from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from hypothesis import strategies as st

from growth_api.app import ingest, money
from growth_api.app.mask import REPLACEMENT

from money_strategies import currencies, minors, money as money_amounts

# -------------------------------------------------------------------------------------------
# The envelope, as the design documents it
# -------------------------------------------------------------------------------------------

#: How Event_Ingest reads each documented field. Four kinds, because `ingest.py` has four readers:
#: non-blank text, a timestamp that parses, the minor-unit integer and the currency code. The kind
#: is what decides both the usable values and the ways a field can carry none.
TOP_LEVEL_KINDS: dict[str, str] = {
    "event_id": "text",
    "event": "text",
    "email": "text",
    "source_ts": "time",
}

PROP_KINDS: dict[str, str] = {
    "payment_id": "text",
    "amount_minor": "int",
    "currency": "currency",
    "plan": "text",
    "paid_at": "time",
    "refunded_at": "time",
    "ref_code": "text",
    "referrer_account_id": "text",
    "referred_account_id": "text",
    "relationship_created_at": "time",
    "attributed_at": "time",
    "trial_start": "time",
    "trial_end": "time",
    "last_active_at": "time",
    "account_id": "text",
}

#: The two props that carry one Money_Amount between them. Named as a pair because they fail as a
#: pair: a minor-unit count with no currency is not an amount, which is why `ingest.MONEY_AMOUNT`
#: is one required field and why a missing currency is `bad_currency` rather than `missing_amount`.
MONEY_FIELDS: tuple[str, str] = ("amount_minor", "currency")

#: Which props the envelope table associates with each event, required and optional together.
#: Required-ness is deliberately *not* encoded here -- `ingest.REQUIRED_PROPS` is the only
#: authority on that, and a second copy would be a second thing to keep true.
#:
#: `trial_start` and `trial_end` are given to both trial events: the table lists the pair against
#: the pair of events without saying which belongs to which, and since neither is required, the
#: widest reading costs nothing and generates the most.
TABLE_FIELDS: dict[str, tuple[str, ...]] = {
    "signed_up": ("ref_code", "referrer_account_id", "attributed_at"),
    "payment_succeeded": ("payment_id", "amount_minor", "currency", "plan", "paid_at"),
    "refunded": ("payment_id", "refunded_at"),
    "referral_linked": (
        "referrer_account_id", "referred_account_id", "relationship_created_at", "ref_code",
    ),
    "trial_started": ("trial_start", "trial_end"),
    "trial_ended": ("trial_start", "trial_end"),
    "last_active": ("last_active_at",),
}

#: `props.account_id` -- "optional on any event" in the table, including an unknown name.
ANY_EVENT_PROPS: tuple[str, ...] = ("account_id",)

#: What can happen to one field in a generated payload. Five fates, because `ingest.py` answers
#: four of them identically and the strategy's job is to be able to tell them apart:
#:
#: * ``valid``  -- a value the matching reader accepts.
#: * ``absent`` -- the key is not in the object at all.
#: * ``blank``  -- present, and empty or whitespace, which `.strip()` empties.
#: * ``null``   -- present as JSON ``null``.
#: * ``wrong``  -- present, of a type the reader refuses; and for the kinds where a well-typed
#:                 string can still be unreadable, a string it refuses (``"yesterday"``, ``"ZZZ"``).
FATES: tuple[str, ...] = ("valid", "absent", "blank", "null", "wrong")

#: The fates a damaged payload draws from, weighted so that `valid` is as likely as all four
#: damaging fates together. Not cosmetic: `event`, `email` and `event_id` are checked before
#: anything in `props`, so a payload reaches the per-event answers only when all three are usable.
#: At uniform weights that is one draw in 125, and a measured run of 250 examples produced only
#: `missing_event`, `missing_email`, `missing_event_id` and `malformed_json` -- the per-field
#: reasons this module exists to generate were effectively unreachable. At these weights they are
#: not. Derived from `FATES` so a fate added there is weighted automatically.
_WEIGHTED_FATES: tuple[str, ...] = ("valid",) * 4 + tuple(f for f in FATES if f != "valid")

#: How `props._src` relates to the payload's `event_id`: not sent at all, sent with facts whose
#: digest *is* the supplied id, or sent with facts implying a different one. The third is the only
#: way `Accepted.id_mismatch` becomes True, and it is still an acceptance (R3.1).
SOURCE_MODES: tuple[str, ...] = ("absent", "matching", "mismatched")


def table_props(event: str) -> tuple[str, ...]:
    """Every props field the envelope table associates with `event`, in table order.

    An unrecognised name gets `ANY_EVENT_PROPS` alone, which is the honest answer: R2.7 parks an
    unknown event without knowing anything about its props.
    """
    return TABLE_FIELDS.get(event, ()) + ANY_EVENT_PROPS


def required_props(event: str) -> tuple[str, ...]:
    """The props `ingest.py` demands for `event`, with the Money_Amount pseudo-field expanded.

    `REQUIRED_PROPS` names one required field `amount`; the payload carries two keys for it. This
    is the one place that expansion happens, so `valid_payload()` cannot send half an amount.
    """
    expanded: list[str] = []
    for field in ingest.REQUIRED_PROPS.get(event, ()):
        expanded.extend(MONEY_FIELDS if field == ingest.MONEY_AMOUNT else (field,))
    return tuple(expanded)


# Import-time drift guards, in the style of ingest.py's own: a field added to REQUIRED_PROPS that
# this module cannot generate would otherwise surface as a property test that fails for a reason
# having nothing to do with the property.
_unlisted = {
    (event, field)
    for event in ingest.REQUIRED_PROPS
    for field in required_props(event)
    if field not in table_props(event) or field not in PROP_KINDS
}
if _unlisted:  # pragma: no cover - guards an incomplete edit
    raise RuntimeError(
        "saas_strategies cannot generate required fields: "
        + ", ".join(event + "." + field for event, field in sorted(_unlisted))
    )

# The kinds themselves have to agree, or a "valid" draw here is a rejected payload there. Read
# from ingest's private table on purpose: being told at import that the two disagree is the whole
# value, and there is no public accessor for it.
_disagreeing = {
    field: (kind, PROP_KINDS[field])
    for field, kind in ingest._FIELD_KINDS.items()
    if field != ingest.MONEY_AMOUNT and PROP_KINDS.get(field) != kind
}
if _disagreeing:  # pragma: no cover - guards an incomplete edit
    raise RuntimeError(
        "saas_strategies and ingest._FIELD_KINDS disagree about how to read: "
        + ", ".join(sorted(_disagreeing))
    )


# -------------------------------------------------------------------------------------------
# Values
# -------------------------------------------------------------------------------------------

#: Characters that survive `.strip()`. Built by exclusion rather than from an ASCII literal so a
#: generated identifier can hold any script -- a plan name or account id from a non-English SaaS
#: row is not a special case -- while holding no character `_usable_text` would strip away. The
#: categories removed are exactly the ones `str.isspace()` covers, plus surrogates, which cannot
#: be encoded. NUL goes with them: a TEXT column cannot hold one, so a *valid* value must not.
_NON_SPACE = st.characters(exclude_categories=("Cc", "Cs", "Zl", "Zp", "Zs"), codec="utf-8")

#: Identifier-shaped text, the form the design's example payload shows (`"pay_QmX1k9ab"`).
_IDENTIFIERS = st.from_regex(r"\A(pay|sub|acct|plan|ref|aff)_[a-zA-Z0-9]{4,12}\Z")

#: Short on purpose. A body over 65536 bytes is rejected for its size before anything else is
#: looked at, so a generator with a long tail would spend its draws on `too_large` and reach the
#: field-level answers rarely. The oversized case is one line in a test, not a job for this module.
_MAX_TEXT = 24


def usable_text():
    """Non-blank text: what `ingest._usable_text` accepts, and so what an identifier field holds.

    Built as optional padding around a non-whitespace core rather than as filtered `st.text()`.
    `st.text().filter(lambda s: s.strip())` throws away a large share of its draws near the empty
    string, which is where shrinking spends its time, and buys a health check for nothing: the
    padding puts leading and trailing whitespace back into the space deliberately, since a field
    that arrives as `" pay_1 "` is usable and must not be read as blank.
    """
    pad = st.sampled_from(["", " ", "  ", "\t", "\n "])
    core = st.one_of(
        _IDENTIFIERS,
        st.text(alphabet=_NON_SPACE, min_size=1, max_size=_MAX_TEXT),
    )
    return st.builds(lambda before, text, after: before + text + after, pad, core, pad)


def blank_values():
    """Present but empty. Every one of these strips to `""`, which is `ingest.py`'s "no value"."""
    return st.sampled_from(["", " ", "   ", "\t", "\n", "\r\n", " \t \n "])


#: Datetime window for generated timestamps. Bounded, and not at the type's limits, because
#: `source_ts` and the event timestamps feed the delivery-lag measure (R5.6) and the hold-period
#: gate: a year-1 timestamp parses perfectly and makes a lag of two millennia the modal draw,
#: which would swamp the window those measures are read in. The unparseable cases are generated
#: explicitly instead, by `unparseable_timestamps()`.
_EARLIEST = datetime(2000, 1, 1)
_LATEST = datetime(2040, 12, 31, 23, 59, 59)

_DATETIMES = st.datetimes(min_value=_EARLIEST, max_value=_LATEST)


def timestamps():
    """RFC 3339 text that `ingest._usable_time` parses, in the several shapes a producer sends.

    The naive, `Z`-suffixed and offset forms are all real: PostgreSQL renders an offset, the
    design's example payload uses `Z`, and `datetime.isoformat()` of a naive row gives neither.
    The nine-fractional-digit form is the one worth naming -- `fromisoformat` refuses it and
    `ingest._SUB_MICRO` trims it, so it is the only shape that exercises that substitution.
    """
    return st.one_of(
        _DATETIMES.map(lambda when: when.isoformat()),
        _DATETIMES.map(lambda when: when.isoformat() + "Z"),
        _DATETIMES.map(lambda when: when.isoformat() + "+05:30"),
        _DATETIMES.map(lambda when: when.strftime("%Y-%m-%dT%H:%M:%S") + ".481123456Z"),
        _DATETIMES.map(lambda when: when.strftime("%Y-%m-%d")),
        _DATETIMES.map(lambda when: when.strftime("%Y-%m-%d %H:%M:%S")),
    )


def unparseable_timestamps():
    """Text that is not a timestamp. Constructed, never filtered: the letters-only strategy cannot
    accidentally produce a date, so there is nothing to reject.

    `"1762074862"` is the realistic member -- a producer sending epoch seconds where the envelope
    documents RFC 3339 -- and `"2026-13-45T99:99:99Z"` is the right shape with impossible numbers.
    """
    return st.one_of(
        st.sampled_from([
            "yesterday", "now", "2026-13-45T99:99:99Z", "02/11/2026", "1762074862",
            "2026-11-02T09:14:22.481ZZ", "0000-00-00", "2026-11-02T", "T09:14:22Z",
        ]),
        st.from_regex(r"\A[a-z]{1,12}\Z"),
    )


#: Currency codes `money.parse_currency` refuses, named one by one (R2.8, R6.3). Three groups are
#: worth seeing in a counterexample: the case and whitespace near-misses, which `parse_currency`
#: deliberately does not repair, so that it and Event_Ingest accept exactly the same set; `"XXX"`
#: and `"XAU"`, which are real ISO 4217 codes that `money.EXPONENTS` leaves out because an amount
#: in them has no minor unit; and `"ZZZ"`, three uppercase letters that are not a currency, which
#: is why membership rather than shape is the test.
NEAR_MISS_CURRENCIES: tuple[str, ...] = (
    "", "inr", "Inr", "INR ", " INR", "I NR", "INRX", "IN", "ZZZ", "XXX", "XAU", "XDR",
    "123", "\u20b9", "\uff29\uff2e\uff32", "usd", "Eur",
)

_known = tuple(code for code in NEAR_MISS_CURRENCIES if code in money.EXPONENTS)
if _known:  # pragma: no cover - guards an edit to money.EXPONENTS
    raise RuntimeError(
        "saas_strategies.NEAR_MISS_CURRENCIES names codes money.EXPONENTS now holds: "
        + ", ".join(_known)
    )


def currency_codes():
    """A valid code, from `money_strategies.currencies()` -- every exponent class equally likely."""
    return currencies()


def unknown_currency_codes():
    """Strings `money.parse_currency` refuses. Two sources, and the filters reject almost nothing:
    the table holds about 160 of the 17576 three-letter codes, so the regex branch passes 99% of
    its draws and nothing here is at risk of over-filtering.
    """
    return st.one_of(
        st.sampled_from(NEAR_MISS_CURRENCIES),
        st.from_regex(r"\A[A-Z]{3}\Z").filter(lambda code: code not in money.EXPONENTS),
        st.text(max_size=5).filter(lambda code: code not in money.EXPONENTS),
    )


def money_props():
    """`{"amount_minor": ..., "currency": ...}` -- one Money_Amount as the envelope carries it.

    Drawn as a single `Money` from `money_strategies` so the pair is one value and the currency
    comes from the shared strategy rather than from a second table here. Every exponent class is
    therefore reachable through a payload, which is what keeps Property 4 from being an INR test.
    """
    return money_amounts().map(
        lambda amount: {"amount_minor": amount.minor, "currency": amount.currency}
    )


_WRONG_CONTAINERS = st.one_of(
    st.lists(st.text(max_size=4), max_size=3),
    st.dictionaries(st.text(min_size=1, max_size=4), st.integers(min_value=-99, max_value=99),
                    max_size=2),
)

#: Wrong-typed scalars. NaN and the infinities are excluded on purpose: `json` round-trips them
#: but `jsonb` refuses them, so generating one would fail a later Event_Store insert for a reason
#: that has nothing to do with the property under test.
_WRONG_SCALARS = st.one_of(
    st.booleans(),
    st.integers(min_value=-10 ** 6, max_value=10 ** 6),
    st.floats(allow_nan=False, allow_infinity=False, min_value=-10 ** 6, max_value=10 ** 6),
)


def wrong_values(kind: str):
    """Values of a type (or form) the reader for `kind` refuses. All JSON-serialisable, because a
    payload that cannot be serialised cannot be delivered, and the route sees bytes.
    """
    if kind == "int":
        # The numeric string is the realistic one: a bridge that interpolated the column into a
        # template sends `"249900"`. `True` is the subtle one -- it is an `int` to `isinstance`,
        # which is exactly why `money_of` tests for `bool` before it tests for `int`.
        return st.one_of(
            st.booleans(),
            st.floats(allow_nan=False, allow_infinity=False, min_value=-10 ** 6,
                      max_value=10 ** 6),
            st.integers(min_value=-10 ** 9, max_value=10 ** 9).map(str),
            _WRONG_CONTAINERS,
        )
    if kind == "time":
        return st.one_of(_WRONG_SCALARS, _WRONG_CONTAINERS, unparseable_timestamps())
    if kind == "currency":
        return st.one_of(_WRONG_SCALARS, _WRONG_CONTAINERS, unknown_currency_codes())
    return st.one_of(_WRONG_SCALARS, _WRONG_CONTAINERS)


def usable_value(kind: str):
    """A value the reader for `kind` accepts."""
    if kind == "text":
        return usable_text()
    if kind == "time":
        return timestamps()
    if kind == "int":
        return minors()
    if kind == "currency":
        return currency_codes()
    raise ValueError("no strategy for field kind " + repr(kind))


def unusable_value(kind: str):
    """Present, and carrying nothing the reader for `kind` can use: blank, null or wrong-typed.

    The three collapse to one `missing_<field>` reason in `ingest.py`. They are generated apart so
    a property can show that they do, rather than assume it.
    """
    return st.one_of(blank_values(), st.none(), wrong_values(kind))


# -------------------------------------------------------------------------------------------
# Event names
# -------------------------------------------------------------------------------------------

def event_names():
    """One of the twelve names Event_Ingest recognises (R2.1, R2.2)."""
    return st.sampled_from(sorted(ingest.EVENT_NAMES))


#: Near-miss names, derived from the vocabulary rather than written out: a case variant, a trailing
#: dot, a plural, a prefix one character short, and the hyphen and run-together spellings. Property
#: 5 names the first three.
#:
#: Every variant is checked against the vocabulary *after* stripping, which is the subtlety that
#: makes this list correct: `ingest.ingest` reads the event name through `_usable_text`, so
#: `" signed_up "` normalises to a recognised name and is not a near miss at all. A strategy that
#: generated whitespace padding as a "miss" would assert that a known event is parked.
NEAR_MISS_EVENT_NAMES: tuple[str, ...] = tuple(sorted({
    variant
    for name in sorted(ingest.EVENT_NAMES)
    for variant in (
        name.upper(), name.title(), name + ".", name + "s", name[:-1],
        name.replace("_", "-"), name.replace("_", ""), name + "_v2",
    )
    if variant.strip() and variant.strip() not in ingest.EVENT_NAMES
}))

_recognised = tuple(n for n in NEAR_MISS_EVENT_NAMES if n.strip() in ingest.EVENT_NAMES)
if _recognised or not NEAR_MISS_EVENT_NAMES:  # pragma: no cover - guards an edit to EVENT_NAMES
    raise RuntimeError(
        "saas_strategies.NEAR_MISS_EVENT_NAMES is empty or names recognised events: "
        + ", ".join(_recognised)
    )


def near_miss_event_names():
    """A usable event name that is *not* in the vocabulary, so R2.7 parks it.

    The generated branch is filtered against the vocabulary for completeness, not for effect: the
    chance that free text equals one of twelve fixed names is negligible, so nothing is rejected
    in practice.
    """
    return st.one_of(
        st.sampled_from(NEAR_MISS_EVENT_NAMES),
        usable_text().filter(lambda name: name.strip() not in ingest.EVENT_NAMES),
    )


def event_ids():
    """An Event_Id. The hex digest is the real shape (R3.1); the short forms are what the existing
    example tests send, and `ingest.py` requires only non-blank text.

    A test that needs several *distinct* ids should draw a list with `unique=True`: nothing here
    promises uniqueness, and `usable_text()` collides readily by design.
    """
    return st.one_of(
        st.from_regex(r"\A[0-9a-f]{64}\Z"),
        st.from_regex(r"\A(e|evt)-[0-9]{1,6}\Z"),
        usable_text(),
    )


def source_facts_props():
    """The reserved `props._src` object: the five facts the Event_Id digest is taken over.

    Undocumented in the envelope table -- see the module docstring. The primary key is drawn as
    text *or* an integer because a source table's key is either, and `ingest._fact_text` renders an
    integer key as text so the Python digest matches the trigger's `concat_ws`.
    """
    return st.fixed_dictionaries({
        "schema": st.sampled_from(["public", "auth", "billing"]),
        "table": st.sampled_from(["payments", "users", "referral_relationships", "subscriptions"]),
        "pk": st.one_of(
            st.integers(min_value=1, max_value=10 ** 9),
            st.from_regex(r"\A[0-9a-f]{8}\Z"),
        ),
        "op": st.sampled_from(["INSERT", "UPDATE", "DELETE"]),
        "changed_at": timestamps(),
    })


def non_object_props():
    """A `props` that is present and is not an object, which is `malformed_json` (R2.5's converse).

    `None` is deliberately absent: an absent or null props is an *empty* props, not a malformed
    one, and generating it here would make a test assert a rejection that does not happen.
    """
    return st.one_of(
        st.text(max_size=12),
        st.integers(min_value=-10 ** 6, max_value=10 ** 6),
        st.booleans(),
        st.lists(st.text(max_size=4), max_size=3),
        st.floats(allow_nan=False, allow_infinity=False, min_value=-10 ** 6, max_value=10 ** 6),
    )


# -------------------------------------------------------------------------------------------
# Emails
# -------------------------------------------------------------------------------------------

#: The character `REPLACEMENT` is a run of. Derived, not written as `"*"`, so the "local part made
#: entirely of the replacement character" case follows `mask.py` instead of a literal that could
#: fall out of step with it. The guard below fires if the constant stops being a single repeated
#: character, because that case has no meaning once it does.
RUN_CHAR = REPLACEMENT[:1]

if not REPLACEMENT or set(REPLACEMENT) != {RUN_CHAR}:  # pragma: no cover - guards a mask.py edit
    raise RuntimeError(
        "mask.REPLACEMENT is no longer a run of one character (" + repr(REPLACEMENT)
        + "), so 'a local part made entirely of the replacement character' needs restating"
    )

#: Characters a local part may plausibly hold, including the three that matter: the replacement
#: character, `"@"` and the double quote. Excluding any of them would leave exactly the shapes
#: `email()` exists to reach ungenerated.
LOCAL_ALPHABET = (
    "abzABZ019.-_+" + RUN_CHAR + "@\"' \u00e9\u03a9\u6f22\U0001f642"
)

#: The same alphabet without `"@"`, for fragments that must not move the split point. `mask_email`
#: splits at the *last* `"@"`, so a generated domain holding one would silently redefine which
#: part of the address is the local part.
_NO_AT = LOCAL_ALPHABET.replace("@", "")


def domains():
    """A domain: never holding `"@"`, and including the empty one.

    `"alice@"` is not degenerate -- it has a local part, so it masks to `"a*****@"` and keeps its
    empty domain -- which is why `""` is in the list rather than treated as a non-address.
    """
    return st.one_of(
        st.sampled_from([
            "vyomquant.in", "gmail.com", "sub.domain.co.uk", "\u0394\u03a9.example",
            "xn--80ak6aa92e.com", "localhost", "",
        ]),
        st.text(alphabet="abzvyomquant0129.-", max_size=20),
    )


def single_characters():
    """One code point, non-blank: the local part R17.3 is about, and the head of a self-mask.

    Non-blank because a blank local part is a different case -- `ingest._usable_text` would read
    the whole address as missing -- and because `" *****@d"` proves nothing `"a*****@d"` does not.
    """
    return st.one_of(
        st.sampled_from(["a", "A", "0", RUN_CHAR, "_", "\u00e9", "\u6f22", "\U0001f642"]),
        st.text(alphabet=_NON_SPACE, min_size=1, max_size=1),
    )


def replacement_runs():
    """A local part made entirely of the replacement character, at every length around the run.

    Length five is the false-pass trap Property 16 is written against: `"*****@d"` masks to
    `"******@d"`, six run characters rather than five, and "the input's local part is absent from
    the output" is vacuously true there while the structural equality still pins it.
    """
    return st.integers(min_value=1, max_value=12).map(lambda count: RUN_CHAR * count)


def quoted_local_parts():
    """A quoted local part, which may itself contain `"@"`: `'"alice@home"@vyomquant.in'`.

    This is why `mask.py` splits at the last `"@"` and not the first. Splitting at the first would
    read `'home"'` as part of the domain and render it, leaking the tail the quoting hid.
    """
    return st.builds(
        lambda inner: '"' + inner + '"',
        st.text(alphabet=LOCAL_ALPHABET, min_size=1, max_size=12),
    )


def local_parts():
    """A non-empty local part, across every shape the design names.

    The fuzzed branches come first and the named shapes second; the named ones are not decoration,
    since a shape reached only by chance is a shape the suite cannot be said to cover.
    """
    return st.one_of(
        st.text(alphabet=LOCAL_ALPHABET, min_size=1, max_size=_MAX_TEXT),
        st.text(min_size=1, max_size=12),                       # the whole unicode space
        single_characters(),
        replacement_runs(),
        quoted_local_parts(),
        single_characters().map(lambda head: head + REPLACEMENT),   # already its own mask
        st.builds(lambda a, b: a + "@" + b,                         # several "@"
                  st.text(alphabet=_NO_AT, min_size=1, max_size=8),
                  st.text(alphabet=_NO_AT, min_size=1, max_size=8)),
        st.sampled_from([
            "alice", "a", "A", "alice.bob+tag", '"alice@home"', "a@b", REPLACEMENT,
            "a" + REPLACEMENT, "\U0001f642\u6f22\u03a9", "\u00e9lise",
        ]),
    )


def self_masking_emails():
    """Addresses that already *are* their own mask, so `mask_email` returns its input exactly.

    `"a*****@vyomquant.in"` is the family: its local part is `local[:1] + REPLACEMENT`, so masking
    it is a no-op. Constructed rather than hoped for -- this is the one input shape on which the
    "output is never the input" intuition is false, and a strategy that could not reach it would
    let Property 16 state its bound without ever testing it at its fixed point.
    """
    return st.builds(
        lambda head, domain: head + REPLACEMENT + "@" + domain,
        single_characters(),
        domains(),
    )


def addresses():
    """A local part and a domain joined by `"@"`. The local part is never empty."""
    return st.builds(lambda local, domain: local + "@" + domain, local_parts(), domains())


def usable_emails():
    """An address an envelope can carry: non-blank, so `ingest._usable_text` reads it.

    Mixed case is in the space on purpose -- Event_Ingest lower-cases the address before storage,
    so a value that changes under `.lower()` is what shows the normalisation happened.
    """
    return st.one_of(
        st.builds(
            lambda local, domain: local + "@" + domain,
            st.one_of(
                _IDENTIFIERS,
                st.text(alphabet=_NON_SPACE, min_size=1, max_size=_MAX_TEXT),
                single_characters(),
                single_characters().map(lambda head: head + REPLACEMENT),
                replacement_runs(),
                quoted_local_parts(),
            ),
            domains(),
        ),
        st.sampled_from([
            "User@Example.com", "alice@vyomquant.in", "a@vyomquant.in",
            "a" + REPLACEMENT + "@vyomquant.in", REPLACEMENT + "@vyomquant.in",
            '"alice@home"@vyomquant.in', "a@b@vyomquant.in", "\u00e9lise@vyomquant.in",
        ]),
    )


def email():
    """`str | None`: the whole space `mask_email` is total over.

    Every shape the design names is a branch: unicode and quoted local parts and several `"@"`
    through `local_parts()`, a run of the replacement character, a single-character local part, the
    already-masked family, the empty string, text with no `"@"` at all, an empty local part, and
    `None` -- the realistic one, a NULL email column.

    `mask_email` returns its input only on the already-masked family; `""` and `None` return the
    bare `REPLACEMENT`. See the module docstring on the design's wording here.
    """
    return st.one_of(
        addresses(),
        self_masking_emails(),
        st.just(""),
        st.none(),
        st.text(alphabet=_NO_AT, max_size=20),              # no "@": degenerate
        domains().map(lambda domain: "@" + domain),         # empty local part: degenerate
        blank_values(),
    )


# -------------------------------------------------------------------------------------------
# Payloads
# -------------------------------------------------------------------------------------------

class Damaged(NamedTuple):
    """A payload built to be rejected, and the facts about how it was built.

    `damaged` holds `ingest.REQUIRED_PROPS` field names -- the Money_Amount pseudo-field `amount`
    among them, not the two keys that carry it -- because the rejection reason is named after the
    required field, not after the key. It is unordered on purpose: which of several damaged fields
    the reason names is the contract's business, and a strategy that encoded the check order would
    hand the property under test its own answer.
    """

    body: dict
    event: str
    damaged: frozenset


def _fate(required: bool, damage: bool):
    """Which fates a field may suffer. A required field in an undamaged payload has exactly one."""
    if damage:
        return st.sampled_from(_WEIGHTED_FATES)
    return st.just("valid") if required else st.sampled_from(("valid", "absent"))


@st.composite
def _envelope(draw, event, damage, props_override, source_facts):
    """The shared builder behind `event_payload()` and `valid_payload()`."""
    name = event if event is not None else draw(
        st.one_of(event_names(), near_miss_event_names())
    )
    mode = source_facts if source_facts is not None else draw(st.sampled_from(SOURCE_MODES))
    facts = draw(source_facts_props()) if mode != "absent" else None

    # One Money, split across the two keys that carry it, so the pair is consistent and the
    # currency comes from money_strategies.
    amount = draw(money_props())
    required = frozenset(required_props(name))

    props: dict = {}
    for field in table_props(name):
        fate = draw(_fate(field in required, damage))
        if fate == "absent":
            continue
        if fate == "valid":
            props[field] = amount[field] if field in MONEY_FIELDS else draw(
                usable_value(PROP_KINDS[field])
            )
        elif fate == "blank":
            props[field] = draw(blank_values())
        elif fate == "null":
            props[field] = None
        else:
            props[field] = draw(wrong_values(PROP_KINDS[field]))

    if facts is not None:
        props[ingest.SOURCE_FACTS_KEY] = facts

    # The id the facts imply, when they are all there and the caller asked for agreement. Anything
    # else is an arbitrary id, which is a mismatch whenever the facts are present -- accepted, with
    # `id_mismatch` set (R3.1).
    if facts is not None and mode == "matching":
        valid_event_id = ingest.derive_event_id(*(facts[fact] for fact in ingest.SOURCE_FACTS))
    else:
        valid_event_id = draw(event_ids())

    body: dict = {}

    def place(key, kind, valid, required_field=True):
        fate = draw(_fate(required_field, damage))
        if fate == "absent":
            return
        if fate == "valid":
            body[key] = draw(valid)
        elif fate == "blank":
            body[key] = draw(blank_values())
        elif fate == "null":
            body[key] = None
        else:
            body[key] = draw(wrong_values(kind))

    place("event", "text", st.just(name))
    place("email", "text", usable_emails())
    place("event_id", "text", st.just(valid_event_id))
    # `source_ts` is optional here even in an undamaged payload: the envelope table marks it
    # required and `ingest.py` accepts its absence, and this module follows the code. See the
    # module docstring.
    place("source_ts", "time", timestamps(), required_field=False)

    # An absent props and an empty one are the same payload to Event_Ingest, and different bytes
    # to the route, so both are generated.
    carry_empty_props = draw(st.booleans())
    if props or carry_empty_props:
        body["props"] = props

    # One draw in six replaces props wholesale with a non-object, which is `malformed_json` -- the
    # case that separates "no props" from "props the bridge mangled".
    if damage and draw(st.integers(min_value=0, max_value=5)) == 0:
        body["props"] = draw(non_object_props())

    if props_override:
        base = body.get("props")
        body["props"] = {**base, **props_override} if isinstance(base, dict) else dict(
            props_override
        )
    return body


def event_payload(event=None, props_override=None, source_facts=None):
    """A delivery envelope, anywhere in the documented space. Acceptance is not promised.

    Every field in the envelope table is generated, each independently valid, absent, blank, null
    or wrong-typed, under a name drawn from the twelve or from the near misses, with `props`
    occasionally a non-object. That width is the point: this is the strategy for a property that
    quantifies over payloads rather than over *good* payloads.

    `event` pins the name. `props_override` is a plain mapping merged last and authoritative --
    `event_payload(event="payment_succeeded", props_override={"currency": "ZZZ"})` is how Property
    3 puts one code in an otherwise generated payload. `source_facts` is one of `SOURCE_MODES`,
    and defaults to drawing all three.
    """
    return _envelope(event, True, props_override, source_facts)


def valid_payload(event=None, props_override=None, source_facts=None):
    """An envelope Event_Ingest accepts: every required field present and usable.

    Accepted includes the near-miss names, which have no required fields and are parked under R2.7,
    and includes a payload whose `event_id` disagrees with its `props._src` digest, which is
    accepted with `id_mismatch` set. It is the base for `damaged_payload()` and the payload a
    signature or round-trip property needs, where a rejection would be noise.

    Pass `props_override` to make one field invalid in an otherwise valid payload -- the shape the
    currency property needs.
    """
    return _envelope(event, False, props_override, source_facts)


@st.composite
def damaged_payload(draw, event=None):
    """A `Damaged`: a payload Event_Ingest rejects, and which of its required fields were ruined.

    Built by taking a valid payload and rendering a non-empty subset of the event's required
    fields unusable -- absent, blank, null or wrong-typed, which is the "proper subset" Property 2
    quantifies over. The event is drawn from the three that have required fields, since no subset
    of nothing can be missing.

    `currency` is never damaged here, and that is a contract rather than an oversight: an absent or
    unrecognised currency is `bad_currency`, checked before the per-event fields, so damaging it
    would change which reason comes back. The Money_Amount is damaged through `amount_minor` alone,
    and reported as `amount` -- the name its reason is built from. Property 3 owns the currency.
    """
    name = event if event is not None else draw(st.sampled_from(sorted(ingest.REQUIRED_PROPS)))
    fields = ingest.REQUIRED_PROPS.get(name, ())
    if not fields:
        raise ValueError(
            repr(name) + " has no required fields, so no subset of them can be missing"
        )

    body = draw(valid_payload(event=name))
    # `props` is always present here: every event with required fields has them placed by
    # `valid_payload`, so the object cannot have been omitted as empty.
    chosen = draw(st.lists(st.sampled_from(fields), min_size=1, unique=True))
    props = body["props"]
    for field in chosen:
        key = "amount_minor" if field == ingest.MONEY_AMOUNT else field
        kind = PROP_KINDS[key]
        fate = draw(st.sampled_from(("absent", "blank", "null", "wrong")))
        if fate == "absent":
            props.pop(key, None)
        elif fate == "blank":
            props[key] = draw(blank_values())
        elif fate == "null":
            props[key] = None
        else:
            props[key] = draw(wrong_values(kind))
    return Damaged(body=body, event=name, damaged=frozenset(chosen))


# =================================================================================================
# Creator_World (R15.4, R22.5)
# =================================================================================================

#: Start of the lowest commission band, in minor units. Creator `i` draws its amounts from
#: `[_BAND * 10**i, 2 * _BAND * 10**i)`, so every band sits a decade above the one below it.
#:
#: A decade apart, rather than adjacent, because the portal renders derived totals beside raw
#: amounts: the "Ready for payout" card holds the sum of the payable commissions of one creator.
#: Under adjacent spacing the sum of three band 0 amounts lands inside band 2 -- 100000 + 100001
#: + 100002 is 300003, and band 2 would be [300000, 399999] -- so a total belonging to one
#: creator would render the exact string of a commission belonging to another, and the isolation
#: property would report a leak that never happened. A decade keeps any sum of up to three
#: amounts below the next band, since 3 * (2L - 1) < 10L.
#:
#: The base amounts inherit the spacing, being a fixed multiple of the amount. Checked across
#: all three bands: no sum, amount or base range of one creator meets any range of another.
#:
#: Disjoint by construction rather than by `assume` or `unique_by`: a filtered strategy that
#: drew a collision would discard it, leaving the generator correct but slow, and a widened
#: band would quietly start discarding most of its draws. A band from the index cannot collide.
_BAND = 100_000

#: The rate every generated commission is struck at, and the amount-to-base multiple that goes
#: with it. Shared across creators deliberately: a rate does not identify a creator, and two
#: creators on the same published rate is the ordinary case rather than a leak. Only identifying
#: values are made disjoint -- see `Creator.fingerprints`.
_RATE_PCT = "20.00"
_BASE_MULTIPLE = 5

#: The plan vocabulary, also shared across creators for the same reason.
_PLANS = st.sampled_from(("starter", "pro", "scale"))

#: Local parts kept plain on purpose. `local_parts()` generates the adversarial shapes that
#: `mask_email` has to survive, and Property 16 owns those. Here an address only has to be
#: insertable and maskable, so an identifier shape keeps a counterexample readable and leaves
#: the masking edge cases to the property that is about them.
_PLAIN_LOCAL = st.from_regex(r"\A[a-z][a-z0-9._-]{0,10}\Z")

#: Label shape for a generated domain and code. Both get the creator index prefixed by
#: `affiliate_world`, which is what makes them disjoint; the drawn part supplies only variety.
#:
#: The hyphen is excluded from the alphabet, and that exclusion is load-bearing. The index is
#: joined on with "-", so a label allowed to hold one could reproduce the prefix of another
#: creator: the label "c0-ab" drawn at index 1 builds "c1-c0-ab.example", which contains the
#: whole of the index 0 domain "c0-ab.example". The disjointness check in `affiliate_world`
#: would then raise on a draw that is otherwise legitimate -- rarely, because a random label
#: almost never starts with another prefix, which makes it the worst kind of flake. With no
#: hyphen in a label, the separator after the index is the only one in the string, so "c0-"
#: cannot appear inside a domain or a code built at any other index.
_LABEL = st.from_regex(r"\A[a-z][a-z0-9]{1,8}\Z")


class Referral(NamedTuple):
    """One referred account, and the single commission it earned for its creator."""

    email: str
    plan: str
    base_minor: int
    amount_minor: int


class Creator(NamedTuple):
    """One affiliate, holding every generated value that belongs to it and to no other."""

    index: int
    name: str
    code: str
    domain: str
    referrals: tuple[Referral, ...]

    def fingerprints(self) -> tuple[str, ...]:
        """The rendered strings allowed to appear for this creator and for no other one.

        This is the list an isolation property quantifies over, so what is left out matters as
        much as what is included. The plan name and the rate are omitted because both come from
        a shared vocabulary: asserting that "pro" is absent from another page would fail on
        correct behaviour. The email local part is omitted because `mask.mask_email` destroys it.

        The domain is included precisely because masking keeps it. `mask_email` returns
        `local[0] + REPLACEMENT + "@" + domain`, so a domain is the one part of a leaked address
        still legible once rendered -- which is why distinct domains, rather than distinct
        addresses, are what this strategy has to guarantee.

        Money is listed in its canonical rendering rather than as a bare integer, so that a match
        is anchored by the currency symbol and code. Unanchored, `1,000.00` is a substring of
        `11,000.00`, and an isolation assertion would report a leak that is not there.
        """
        money_text = []
        for r in self.referrals:
            money_text.append(money.display(money.Money(r.amount_minor, "INR")))
            money_text.append(money.display(money.Money(r.base_minor, "INR")))
        return (self.name, self.code, self.domain) + tuple(money_text)


class CreatorWorld(NamedTuple):
    """Two or more creators whose generated values cannot be mistaken for one another."""

    creators: tuple[Creator, ...]


@st.composite
def creator(draw, index: int, referrals=(1, 3)):
    """One `Creator` at `index`, drawing only values that this index owns.

    Every distinguishing value carries the index: the code, the email domain, the display name
    and the commission band. The amounts within one creator are drawn unique as well, so that a
    rendered page holds one recognisable money string per referral rather than a repeated one.
    """
    label = draw(_LABEL)
    domain = "c" + str(index) + "-" + label + ".example"
    code = "c" + str(index) + "-" + draw(_LABEL)
    # One word, because the portal greets with `name.split()[0]` and renders no more of it.
    # A two-word name would put the same first word on every page, leaving the greeting --
    # a real place for one creator to surface on the page of another -- with no isolation
    # signal in it at all.
    name = "Creator" + str(index) + label.capitalize()
    low = _BAND * (10 ** index)
    count = draw(st.integers(min_value=referrals[0], max_value=referrals[1]))
    amounts = draw(st.lists(st.integers(min_value=low, max_value=low * 2 - 1),
                            min_size=count, max_size=count, unique=True))
    rows = []
    for j, amount in enumerate(amounts):
        local = draw(_PLAIN_LOCAL) + "-r" + str(j)
        rows.append(Referral(email=local + "@" + domain, plan=draw(_PLANS),
                             base_minor=amount * _BASE_MULTIPLE, amount_minor=amount))
    return Creator(index=index, name=name, code=code, domain=domain, referrals=tuple(rows))


@st.composite
def affiliate_world(draw, creators=(2, 3)):
    """A `CreatorWorld`: two or more creators with disjoint, distinguishable values (R15.4, R22.5).

    What makes an isolation property worth having is that a leak is recognisable. If two creators
    could draw the same referred domain or the same commission amount, a row of B appearing on the
    page of A would be indistinguishable from the data of A, and the test would pass while the
    defect shipped. So no identifying value is drawn from a shared pool.

    The disjointness is asserted here rather than trusted. `_BAND`, the index prefixes and the
    base multiple each guarantee a part of it, and a later edit to any one of them could overlap
    two bands without breaking a single existing test. The check below fails loudly instead, and
    it tests the strong form -- that no fingerprint is a *substring* of one belonging to another
    creator -- because substring containment is how an anchored money string or a domain label
    would collide in practice.
    """
    count = draw(st.integers(min_value=creators[0], max_value=creators[1]))
    world = tuple(draw(creator(index=i)) for i in range(count))
    marks = [c.fingerprints() for c in world]
    for position, mine in enumerate(marks):
        for theirs in marks[position + 1:]:
            for x in mine:
                for y in theirs:
                    if x in y or y in x:
                        raise ValueError(
                            "affiliate_world drew indistinguishable values: "
                            + repr(x) + " and " + repr(y)
                        )
    return CreatorWorld(creators=world)
