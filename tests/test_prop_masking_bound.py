"""Property 16: Email_Mask discloses at most the first character.

Feature: saas-data-integration
Property 16: Email_Mask discloses at most the first character
Validates: Requirements 17.1, 17.2, 17.3, 22.7

The property is stated structurally, as the design requires: the output's local part *equals*
`input_local[:1] + REPLACEMENT`, and therefore has length exactly `1 + len(REPLACEMENT)` whatever
the input's length. The alternative formulation — search the output for the input's local part and
assert it is absent — produces a false pass on an input whose characters coincide with the
replacement run. `"*****@vyomquant.in"` is such an input: it masks to `"******@vyomquant.in"`, six
run characters rather than five, and "the original local part does not appear in the output" is
vacuously satisfied there because the original local part *is* a run of the replacement character.
The generators below reach that input deliberately, and the structural equality pins it.

Both halves of the split are computed here with `rpartition`, which is how `mask.py` splits, so the
test cannot disagree with the implementation about where a local part ends. On
`"a@b@vyomquant.in"` the local part is `"a@b"`; on `'"alice@home"@vyomquant.in"'` it is the quoted
`'"alice@home"'`. Taking the first `"@"` instead would make this file assert a weaker bound than
the module provides.

Standard library and hypothesis only, and no database: `mask_email` is a total pure function over
strings. `tests/saas_strategies.py` (task 5.4) does not exist yet, so the email strategy is local
to this module; the shared one supersedes it later.
"""
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from growth_api.app import mask
from growth_api.app.mask import REPLACEMENT, mask_email

#: Characters a local part may plausibly hold, deliberately including the replacement character
#: itself and `"@"`. The replacement character is what makes an input coincide with the run, and
#: `"@"` is what produces multiple-separator and quoted-local-part addresses, so excluding either
#: would leave exactly the cases this property exists to pin ungenerated.
LOCAL_ALPHABET = 'abzABZ019.-_+*@"\' \u00e9\u03a9\u6f22\U0001f642'

#: The same alphabet without `"@"`, for the places where a generated fragment must not move the
#: split point.
PLAIN_ALPHABET = LOCAL_ALPHABET.replace("@", "")

#: Non-empty local parts: fuzzed text, then the shapes the design and the task name one by one —
#: a single character (R17.3), the bare replacement run, an already-masked value, a quoted local
#: part holding `"@"`, and a run of the replacement character at every length around five.
LOCAL_PARTS = st.one_of(
    st.text(alphabet=LOCAL_ALPHABET, min_size=1, max_size=24),
    st.text(min_size=1, max_size=12),
    st.sampled_from([
        "a",
        "\U0001f642",
        REPLACEMENT,
        "a" + REPLACEMENT,
        '"alice@home"',
        "alice",
        "a@b",
    ]),
    st.integers(min_value=1, max_value=12).map(lambda n: "*" * n),
)

#: Domains, including the empty one, which R17.1 keeps rather than treats as degenerate. None
#: holds `"@"`, so the separator inserted by a generator is the last one in the address.
DOMAINS = st.one_of(
    st.sampled_from(["vyomquant.in", "gmail.com", "sub.domain.co.uk", "\u0394\u03a9.example", ""]),
    st.text(alphabet="abzvyomquant0129.-", max_size=20),
)

#: Addresses with a non-empty local part.
ADDRESSES = st.builds(lambda local, domain: local + "@" + domain, LOCAL_PARTS, DOMAINS)

#: "For any string": addresses, plus free text that may hold no `"@"` at all.
ANY_STRING = st.one_of(
    ADDRESSES,
    st.text(alphabet=LOCAL_ALPHABET, max_size=30),
    st.text(max_size=16),
)

#: Degenerate inputs, by each of the four routes named in R17.1's design note: a non-string, the
#: empty string, a string with no `"@"`, and a string whose local part is empty.
DEGENERATE = st.one_of(
    st.none(),
    st.integers(),
    st.booleans(),
    st.floats(allow_nan=True),
    st.binary(max_size=8),
    st.lists(st.text(max_size=3), max_size=3),
    st.builds(object),
    st.just(""),
    st.text(alphabet=PLAIN_ALPHABET, max_size=20),
    st.builds(lambda domain: "@" + domain, DOMAINS),
)


def split_as_the_module_does(address):
    """Return `(local, domain)` using `rpartition`, the split `mask_email` performs.

    Shared by every test below so that "the expected local part" has one definition here, and
    that definition is the module's.
    """
    local, _, domain = address.rpartition("@")
    return local, domain


def test_the_replacement_run_is_non_empty_and_holds_no_separator():
    """Generator guard, in the sense of the structural claims below.

    Those claims decompose the *output* with `rpartition("@")` and expect to recover the masked
    local part. That recovery is sound only while `REPLACEMENT` holds no `"@"` of its own. A
    future edit to the constant that broke the assumption would otherwise surface as a baffling
    property failure rather than as this line.
    """
    assert REPLACEMENT != ""
    assert "@" not in REPLACEMENT


@settings(max_examples=400, deadline=None)
@given(address=ANY_STRING)
@example(address="*****@vyomquant.in")          # coincides with the run: the false-pass trap
@example(address="******@vyomquant.in")
@example(address="*@vyomquant.in")
@example(address="a" + REPLACEMENT + "@vyomquant.in")  # already a mask
@example(address="alice@vyomquant.in")
@example(address="a@vyomquant.in")
@example(address="a@b@vyomquant.in")            # local part is "a@b", not "a"
@example(address='"alice@home"@vyomquant.in')   # quoted local part holding "@"
@example(address="\U0001f642\u6f22\u03a9@vyomquant.in")
@example(address="@vyomquant.in")
@example(address="alice@")
@example(address="")
@example(address="no-at-sign-at-all")
def test_the_masked_local_part_equals_the_first_character_and_the_run(address):
    """R17.1, R17.2, R22.7. The bound, stated as an equality rather than as a search."""
    local, domain = split_as_the_module_does(address)
    masked = mask_email(address)

    if not local:
        assert masked == REPLACEMENT
        return

    masked_local, separator, masked_domain = masked.rpartition("@")
    assert separator == "@"
    # The bound itself: one code point of the input, then the fixed run, and nothing else. An
    # input whose local part is a run of the replacement character satisfies this only because
    # the comparison is an equality -- "*****" masks to "******", which is a different string.
    assert masked_local == local[:1] + REPLACEMENT
    # The consequence that makes the bound independent of the input: a fixed-length local part,
    # so the output publishes no length (R17.3).
    assert len(masked_local) == 1 + len(REPLACEMENT)
    assert masked_domain == domain                       # R17.1: the domain is retained unchanged
    assert masked == local[:1] + REPLACEMENT + "@" + domain


@settings(max_examples=300, deadline=None)
@given(
    first=st.text(alphabet=PLAIN_ALPHABET, min_size=1, max_size=1),
    tail_a=st.text(alphabet=PLAIN_ALPHABET, max_size=24),
    tail_b=st.text(alphabet=PLAIN_ALPHABET, max_size=24),
    domain=DOMAINS,
)
@example(first="a", tail_a="", tail_b="lice", domain="vyomquant.in")
def test_local_parts_sharing_a_first_character_mask_to_the_same_value(first, tail_a, tail_b, domain):
    """R17.3. A one-character local part is not a special case and does not advertise itself.

    The named instance is the pinned example: `"a@vyomquant.in"` and `"alice@vyomquant.in"` both
    produce `"a*****@vyomquant.in"`. Generalised, any two local parts agreeing on their first
    character are indistinguishable after masking, whatever their lengths -- which is the same
    claim as the length bound above, read from the attacker's side.
    """
    masked_a = mask_email(first + tail_a + "@" + domain)
    masked_b = mask_email(first + tail_b + "@" + domain)
    assert masked_a == masked_b
    assert len(masked_a.rpartition("@")[0]) == 1 + len(REPLACEMENT)


@settings(max_examples=300, deadline=None)
@given(value=DEGENERATE)
@example(value=None)
@example(value="")
@example(value="not-an-address")
@example(value="@vyomquant.in")
@example(value=b"alice@vyomquant.in")
@example(value=0)
def test_a_degenerate_input_yields_the_bare_run_and_loses_its_domain(value):
    """R17.1, R17.2. Nothing but the constant comes back, so there is no input left to echo.

    Covers all four degenerate routes: a non-string, the empty string, a string with no `"@"`,
    and a string whose local part is empty. The bytes example is the one worth naming -- it holds
    a perfectly readable address, and a `None` check rather than a type check would return it.
    """
    assert mask_email(value) == REPLACEMENT


@settings(max_examples=300, deadline=None)
@given(local=LOCAL_PARTS)
@example(local="alice")
@example(local="a")
def test_an_empty_domain_is_masked_rather_than_treated_as_degenerate(local):
    """R17.1. `"alice@"` returns `"a*****@"`: a local part exists, so it is masked, not discarded."""
    masked = mask_email(local + "@")
    assert masked == local[:1] + REPLACEMENT + "@"
    assert masked != REPLACEMENT
    assert len(masked.rpartition("@")[0]) == 1 + len(REPLACEMENT)


@settings(max_examples=400, deadline=None)
@given(address=ANY_STRING)
@example(address="alice@vyomquant.in")
@example(address="*****@vyomquant.in")
@example(address="a" + REPLACEMENT + "@vyomquant.in")   # the fixed point, see the docstring
@example(address="a" + REPLACEMENT + "@")
@example(address="a@b@vyomquant.in")
def test_the_output_repeats_the_input_only_where_the_input_is_already_its_own_mask(address):
    """R17.2. The invariant that gives the module its purpose, stated at its true strength.

    "The output is never the input" is what the module is for, and it is almost true: it fails on
    exactly one family, the addresses that already *are* masks. `"a*****@vyomquant.in"` has the
    local part `"a*****"`, which is `local[:1] + REPLACEMENT`, so masking it returns it unchanged.
    Such an address is legal -- `"*"` is permitted in an unquoted local part -- so this is not a
    contrived input.

    It is also not a disclosure, and that is why the test asserts the sharp form rather than
    weakening the claim or calling the module wrong. The bound is what R17.2 asks for, and the
    bound holds on the fixed point too: the creator sees one character and a run of five, which is
    the most any input yields. So the precise invariant is an equivalence -- the output repeats the
    input if and only if the input was already its own mask -- and off that family the output
    differs from the input for every address with a local part.

    Stated the other way round, masking is idempotent: a masked value cannot be masked into
    something that reveals more, and re-rendering a value already on a creator's page is a no-op.
    """
    local, _ = split_as_the_module_does(address)
    assume(local)

    masked = mask_email(address)
    already_a_mask = local == local[:1] + REPLACEMENT

    if already_a_mask:
        assert masked == address
    else:
        assert masked != address

    # Holds on both branches, which is the point: the fixed point is within the bound, not an
    # exception to it.
    assert masked.rpartition("@")[0] == local[:1] + REPLACEMENT
    assert mask_email(masked) == masked


@settings(max_examples=200, deadline=None)
@given(address=ANY_STRING)
def test_masking_is_idempotent_over_every_input_including_the_degenerate_ones(address):
    """A corollary of the bound, asserted over the whole input space rather than over addresses.

    A degenerate input masks to the bare run, which holds no `"@"` and is therefore itself
    degenerate, so it masks to the bare run again. Nothing in the module has a second, looser
    pass.
    """
    once = mask_email(address)
    assert mask_email(once) == once
    assert mask.mask_email(mask.REPLACEMENT) == mask.REPLACEMENT
