"""Hypothesis strategies for the money properties, Property 8 above all.

Not a test module. These strategies exist so that a money property is checked across all four
ISO 4217 exponent classes instead of across INR alone. Exponent 2 is the case most likely to pass
by accident, because two fractional digits is what nearly every formatter, parser and NUMERIC
column already assumes; exponent 0 is where a hard-coded decimal point appears, exponent 3 and 4
are where a two-digit assumption loses a digit silently. A round-trip property drawing only INR
would prove almost nothing about `money.py`.

Three choices shape the module.

A currency is drawn by picking an exponent class first and a code within it second, so each class
takes about a quarter of the draws. Sampling uniformly from the ~160 codes in `EXPONENTS` would
spend roughly 85% of a run on exponent 2 and reach the seven exponent-3 codes and the two
exponent-4 codes a handful of times in a hundred examples — often enough to look covered in the
strategy, too rarely to be trusted to catch anything.

The classes are derived from `money.EXPONENTS` rather than restated here. Restating them would
create a second copy of the table that drifts: a code added to the module would sit outside the
generated space with nothing to say so.

Minor-unit counts come from magnitude bands rather than one draw over the whole column range,
because a single draw over a signed 64-bit range is almost always a nineteen-digit number and
would miss the small magnitudes where the text changes shape.
"""
from __future__ import annotations

from hypothesis import strategies as st

from growth_api.app.money import EXPONENTS, Money

#: The signed 64-bit bounds — what the `bigint` minor-unit columns hold, and therefore the range
#: a money property is answerable over. `Money` itself refuses no magnitude, so these bounds come
#: from the schema rather than from the type: a count outside them is a column overflow, which is
#: a different defect with a different fix.
INT64_MIN = -(2 ** 63)
INT64_MAX = 2 ** 63 - 1

#: Currency codes grouped by exponent: ``{0: ("BIF", ...), 2: (...), 3: (...), 4: (...)}``.
#: Sorted so the generated space, and so any shrunk counterexample, is reproducible across runs.
BY_EXPONENT: dict[int, tuple[str, ...]] = {
    exponent: tuple(sorted(code for code, e in EXPONENTS.items() if e == exponent))
    for exponent in sorted(set(EXPONENTS.values()))
}

#: Minor-unit counts every run must draw, whatever else it draws.
#: Zero is the amount a sign test has to admit and the one a parser is most likely to return for
#: text it did not understand. ±1 is the smallest non-zero amount, which formats as "0.001 BHD" and
#: "0.0001 CLF" and is where a formatter that forgets to zero-pad the fraction breaks; -1 also
#: stands in for the negated clawback adjustment, which is a real row and not a hypothetical. The
#: two bounds are where anything that routes the count through a float loses its low digits —
#: a float carries 53 bits, and these need 64.
BOUNDARY_MINORS = (0, 1, -1, INT64_MIN, INT64_MAX)


@st.composite
def currencies(draw):
    """A currency code from `EXPONENTS`, with each exponent class equally likely.

    Class first, then a code inside it. That is the entire point of the strategy: exponent 3 holds
    seven codes and exponent 4 holds two, against roughly 135 at exponent 2, so a flat draw over
    the table leaves the high-exponent cases to chance.

    A test that wants one specific class can sample `BY_EXPONENT[n]` directly.
    """
    exponent = draw(st.sampled_from(sorted(BY_EXPONENT)))
    return draw(st.sampled_from(BY_EXPONENT[exponent]))


def minors():
    """A signed minor-unit count inside the `bigint` range, spread across four magnitude bands.

    The bands are the magnitudes at which money text changes shape, and a draw over the full
    column range reaches none of them: below one major unit the whole number is a zero-padded
    fraction, and the first thousands separator appears at 10**(3 + exponent) minor units — 1,000
    for JPY, 100,000 for INR, 10**6 for BHD, 10**7 for CLF.
    """
    return st.one_of(
        st.sampled_from(BOUNDARY_MINORS),
        # Below one major unit at exponents 2, 3 and 4: the zero-padded fraction, no grouping.
        st.integers(min_value=-9_999, max_value=9_999),
        # Spans the first thousands separator at every exponent in the table.
        st.integers(min_value=-10 ** 8, max_value=10 ** 8),
        # The whole column, so the 19-digit counts and both bounds stay in the space.
        st.integers(min_value=INT64_MIN, max_value=INT64_MAX),
    )


@st.composite
def money(draw, currency=None):
    """One `Money`: a signed count from `minors()` and a code from `currencies()`.

    `currency` pins the code for a test that needs two amounts in deliberately different
    currencies — the commission path's source and settlement pair. A pinned code still goes
    through `Money.__post_init__`, so a typo in a test fails loudly rather than generating nothing.
    """
    code = currency if currency is not None else draw(currencies())
    return Money(draw(minors()), code)
