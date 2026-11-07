"""Property 8: Money text round-trips, and renders at the recorded exponent.

Feature: saas-data-integration
Property 8: For any `Money` value -- any signed 64-bit minor-unit count and any currency in the
table -- `parse_money(format_money(m))` equals `m`, the formatted text carries exactly that
currency's Minor_Unit_Exponent fractional digits, and the displayed text contains the currency
code or its symbol.
Validates: Requirements 6.4, 6.5, 6.8

The exponent classes are the whole point of the file, and the reason it draws through
`tests/money_strategies.py` rather than over INR. Exponent 2 is the case most likely to pass by
accident, because two fractional digits is what nearly every formatter and parser already assumes:
a round trip that only ever saw INR would hold just as well for an implementation with the decimal
point hard-coded. Exponent 0 is where such an implementation shows itself -- JPY has no minor unit
at all, so a point in the text is a point that must not be there. Exponents 3 and 4 are where it
fails silently instead of loudly: BHD renders three fractional digits and CLF four, and a two-digit
assumption keeps two of them and drops the rest without an error. `money()` draws an exponent class
first and a code second, so each class takes about a quarter of the draws, and
`test_the_shared_strategy_reaches_every_exponent_class` below asserts that spread so the property
cannot quietly degenerate into the INR-only test it must not be.

Two things are checked about the rendering rather than one. That the fraction is exactly
`EXPONENTS[code]` digits long is what makes the round trip work *without the parser inferring the
exponent from the text*: `parse_money` reads the trailing code, looks the exponent up, and refuses
text carrying more fractional digits than that code has minor units. So the digit count is not a
cosmetic claim -- it is the premise the recovery of `minor` rests on, and
`test_a_hard_coded_two_digit_fraction_is_refused_or_reads_a_different_amount` states the converse:
text written at the wrong exponent either raises or comes back as a different amount, never as a
quietly rescaled one.

The value in the text is cross-checked against `to_major` instead of being re-derived from
`abs(minor)` with a digit count and a zero-pad, which is what `_grouped` already does internally.
Re-deriving it would restate the implementation and pass by construction; comparing the text's
numeric value with a second, independent function in the module can actually disagree.

Boundaries come from `BOUNDARY_MINORS`: zero, plus and minus one, and both signed 64-bit bounds.
Negative amounts are not a hypothetical -- a refund clawback is stored as the negated settlement
amount -- and the bounds are where anything routing the count through a float loses its low digits.
`test_every_currency_in_the_table_round_trips_at_the_boundary_minors` runs them against every code
in `EXPONENTS` exhaustively, which costs milliseconds and leaves no currency to chance.

`format_money` output is the guaranteed round trip; `display` output is only tolerated (R6.8), and
the tolerance holds because every glyph in `SYMBOLS` is a character `parse_money` deletes. That
condition is asserted on the table itself, so adding a letter-based glyph later -- "Rp", "A$" --
fails there with the reason rather than here as a baffling parse error.

Standard library and hypothesis only, and no database: every function under test is pure text.
"""
from decimal import Decimal

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from growth_api.app.money import (
    EXPONENTS,
    SYMBOLS,
    BadMoneyText,
    Money,
    display,
    format_money,
    parse_money,
    to_major,
)

from money_strategies import BOUNDARY_MINORS, BY_EXPONENT, INT64_MAX, INT64_MIN, money

#: Amounts whose currency is *not* at exponent 2, which is where a two-digit assumption is visible.
#: Built class-first for the same reason `currencies()` is: exponent 4 holds two codes against
#: roughly 135 at exponent 2, so a flat draw would barely reach it.
OUTSIDE_HUNDREDTHS = st.sampled_from(sorted(e for e in BY_EXPONENT if e != 2)).flatmap(
    lambda exponent: st.sampled_from(BY_EXPONENT[exponent]).flatmap(
        lambda code: money(currency=code)
    )
)

#: One amount per exponent class, at a magnitude where the four classes render differently from
#: each other: 1234 minor units is "1,234 JPY", "12.34 INR", "1.234 BHD" and "0.1234 CLF".
ONE_PER_CLASS = (
    Money(1234, "JPY"),
    Money(1234, "INR"),
    Money(1234, "BHD"),
    Money(1234, "CLF"),
)


def split_canonical_text(text):
    """Return `(number, code)` from `format_money` output: the code is the trailing word.

    Split the way `parse_money` splits, with `rpartition`, so this file cannot disagree with the
    module about where the number ends and the code begins.
    """
    number, _, code = text.rpartition(" ")
    return number, code


def rendered_as_if_exponent_two(amount):
    """The text a formatter with a hard-coded two-digit fraction would produce.

    Not what `money.py` does -- the implementation this property exists to rule out, written out
    so the test can point at it.
    """
    digits = str(abs(amount.minor)).rjust(3, "0")
    sign = "-" if amount.minor < 0 else ""
    return f"{sign}{int(digits[:-2]):,}.{digits[-2:]} {amount.currency}"


def the_parser_drops(symbol):
    """Whether `parse_money` deletes every character of `symbol`.

    Mirrors the filter `money.py` builds `_DROP_SYMBOLS` from: a glyph is dropped only when it is
    non-alphanumeric and is not a sign or a separator. This is the condition that makes `display`
    output parseable, and it is asserted over the whole table in
    `test_every_symbol_is_a_glyph_the_parser_drops`.
    """
    return all(not c.isalnum() and c not in ".,-+" for c in symbol)


@settings(max_examples=400, deadline=None)
@given(amount=money())
@example(amount=Money(123456, "INR"))
@example(amount=Money(-123456, "INR"))
@example(amount=Money(0, "INR"))
@example(amount=Money(1234, "JPY"))             # exponent 0: no fraction to lose
@example(amount=Money(-1, "JPY"))
@example(amount=Money(1234, "BHD"))             # exponent 3: "1.234"
@example(amount=Money(1, "BHD"))                # "0.001" -- the zero-padded fraction
@example(amount=Money(1234, "CLF"))             # exponent 4: "0.1234"
@example(amount=Money(-1, "CLF"))
@example(amount=Money(INT64_MIN, "JPY"))        # the column bounds, at the widest and the
@example(amount=Money(INT64_MAX, "CLF"))        # narrowest exponent in the table
@example(amount=Money(INT64_MIN, "INR"))
def test_the_canonical_text_round_trips_for_every_generated_amount(amount):
    """R6.5. Both halves come back: the minor-unit integer and the currency code.

    Asserted field by field as well as by equality, because `Money.__eq__` compares both and a
    failure message naming which half moved is worth the two extra lines. The currency half is not
    a formality: it is what the text carries instead of an exponent, so losing it loses the scale.
    """
    recovered = parse_money(format_money(amount))

    assert recovered.minor == amount.minor
    assert recovered.currency == amount.currency
    assert recovered == amount


@settings(max_examples=400, deadline=None)
@given(amount=money())
@example(amount=Money(123456, "INR"))
@example(amount=Money(-123456, "INR"))
@example(amount=Money(0, "JPY"))
@example(amount=Money(1234, "JPY"))
@example(amount=Money(1, "BHD"))
@example(amount=Money(1, "CLF"))
@example(amount=Money(INT64_MAX, "BHD"))
def test_the_fraction_carries_exactly_the_recorded_currencys_exponent(amount):
    """R6.4. The text is rendered at the recorded currency's Minor_Unit_Exponent.

    "Exactly" in both directions: at exponent 0 there is no decimal point at all, and at every
    other exponent there is one point followed by precisely that many digits. A renderer that
    emitted two digits for BHD would satisfy "has a fraction" and fail here, which is the case the
    equality is for.

    The number's value is then compared with `to_major`, so the digit count cannot be satisfied by
    padding or by dropping a digit -- the text has to mean the same amount.
    """
    exponent = EXPONENTS[amount.currency]
    number, code = split_canonical_text(format_money(amount))

    assert code == amount.currency                      # R6.4/R6.8: the code travels with the number

    whole, point, fraction = number.partition(".")
    if exponent == 0:
        assert point == ""                              # JPY has no minor unit, so no point
        assert fraction == ""
    else:
        assert point == "."
        assert len(fraction) == exponent
        assert fraction.isdigit()

    # The digits say what the amount says. `to_major` is the module's own independent reading of
    # the same Money, so this can disagree -- re-deriving the digits from abs(minor) could not.
    assert Decimal(number.replace(",", "")) == to_major(amount)

    # The sign is carried once, in front, and zero carries none: "-0.00 INR" would round-trip but
    # would still be a wrong rendering of zero.
    assert number.startswith("-") == (amount.minor < 0)
    assert whole.lstrip("-").replace(",", "").isdigit()

    # Thousands grouping, in threes, which is the part `parse_money` strips rather than validates.
    groups = whole.lstrip("-").split(",")
    assert 1 <= len(groups[0]) <= 3
    assert all(len(group) == 3 for group in groups[1:])


@settings(max_examples=300, deadline=None)
@given(amount=OUTSIDE_HUNDREDTHS)
@example(amount=Money(1234, "JPY"))
@example(amount=Money(-1234, "JPY"))
@example(amount=Money(1234, "BHD"))
@example(amount=Money(1000, "BHD"))
@example(amount=Money(1234, "CLF"))
@example(amount=Money(INT64_MAX, "BHD"))
def test_a_hard_coded_two_digit_fraction_is_refused_or_reads_a_different_amount(amount):
    """R6.4, R6.5. Why the recorded exponent has to be the one applied, stated as a failure.

    `rendered_as_if_exponent_two` is what a formatter that assumed two fractional digits would
    emit -- the implementation this property exists to rule out. For any currency outside exponent
    2 its output differs from the canonical text, and reading it back either raises or yields a
    different amount:

    - JPY has no minor unit, so a two-digit fraction is more precision than the code admits and
      `parse_money` raises. That is the loud half.
    - BHD and CLF admit two digits of a three- and four-digit fraction, so the text parses -- into
      an amount scaled by a factor of ten or a hundred. That is the silent half, and the reason
      the digit count is asserted as an equality rather than as a lower bound.

    Zero is excluded because zero is the one amount at which every exponent agrees: "0.00 BHD" and
    "0.000 BHD" are both zero, so the text is wrong while the parsed value is not.
    """
    assume(amount.minor != 0)
    exponent = EXPONENTS[amount.currency]
    misrendered = rendered_as_if_exponent_two(amount)

    assert misrendered != format_money(amount)

    if exponent == 0:
        with pytest.raises(BadMoneyText):
            parse_money(misrendered)
    else:
        # Parses, and is wrong by exactly the exponent difference -- the digit that went missing.
        assert parse_money(misrendered) == Money(
            amount.minor * 10 ** (exponent - 2), amount.currency
        )
        assert parse_money(misrendered) != amount


@settings(max_examples=300, deadline=None)
@given(amount=money())
@example(amount=Money(123456, "INR"))           # has a glyph
@example(amount=Money(-123456, "INR"))          # the sign sits outside it
@example(amount=Money(1234, "JPY"))             # a glyph shared with CNY, which is why the code stays
@example(amount=Money(100, "CHF"))              # no glyph, so display is the canonical text
@example(amount=Money(1, "CLF"))
@example(amount=Money(0, "BHD"))
def test_display_shows_the_code_and_is_tolerated_by_the_parser(amount):
    """R6.8. Page text names the currency, and differs from the canonical text only by the glyph.

    The design asks for "the currency code or its symbol"; the module always carries the code, so
    the stronger form is asserted. A symbol alone would not do: one glyph is both CNY and JPY and
    another is three different rupees, which is the ambiguity `format_money` avoids by using the
    code.

    Stripping the glyph recovers `format_money` output exactly, so R6.4 holds of `display` too --
    it renders at the recorded exponent, because it renders the same number. The round trip is then
    the weaker, tolerated one: `parse_money` accepts page text as a convenience, while only
    `format_money` output is guaranteed to come back, which is why this is checked under the
    condition the tolerance rests on rather than as a promise.
    """
    code = amount.currency
    symbol = SYMBOLS.get(code, "")
    shown = display(amount)

    assert code in shown
    if symbol:
        assert symbol in shown

    stripped = shown.replace(symbol, "", 1) if symbol else shown
    assert stripped == format_money(amount)

    if the_parser_drops(symbol):
        assert parse_money(shown) == amount


def test_every_symbol_is_a_glyph_the_parser_drops():
    """Why the tolerance branch above is not vacuous, asserted on the table rather than a draw.

    `parse_money` deletes exactly the non-alphanumeric, non-separator characters of `SYMBOLS`. A
    glyph added later that is made of letters ("Rp", "A$") would survive the strip and make page
    text unparseable; a glyph holding a separator would be worse, teaching the parser to drop a
    decimal point. Either change belongs in a decision here, not in a surprise in the test above.
    """
    assert SYMBOLS
    unparseable = {code for code, symbol in SYMBOLS.items() if not the_parser_drops(symbol)}
    assert unparseable == set()


@pytest.mark.parametrize("minor", BOUNDARY_MINORS)
def test_every_currency_in_the_table_round_trips_at_the_boundary_minors(minor):
    """R6.5 at the magnitudes that break things, over every code rather than a sample.

    Zero, plus and minus one, and both signed 64-bit bounds -- the range the `bigint` minor-unit
    columns hold. Exhaustive over `EXPONENTS` because it is pure string work and costs
    milliseconds, which buys the claim "any currency in the table" literally instead of
    probabilistically. Minus one is also the shape of a real row: a refund clawback is stored as
    the negated settlement amount.
    """
    for code in EXPONENTS:
        amount = Money(minor, code)
        text = format_money(amount)
        assert parse_money(text) == amount

        whole, _, fraction = split_canonical_text(text)[0].partition(".")
        assert len(fraction) == EXPONENTS[code]
        assert whole.startswith("-") == (minor < 0)


def test_the_shared_strategy_reaches_every_exponent_class():
    """Generator health, in the sense that decides whether the properties above mean anything.

    The round trip is checked over `money()`, so a shared strategy that narrowed to exponent 2 --
    through a later edit, or through `EXPONENTS` losing its exponent-3 and exponent-4 codes --
    would leave every test in this file passing while covering only the case that passes by
    accident. The pinned examples would still hold the four classes individually; nothing else
    would notice that the four hundred draws stopped looking.

    So the draws are collected and counted. Each class is asserted to take at least a twentieth of
    them, against an expected quarter: enough margin that a correct strategy cannot trip it, and
    tight enough that a class reached only incidentally is a failure rather than a footnote.
    """
    drawn = []

    @settings(max_examples=200, deadline=None)
    @given(amount=money())
    def collect(amount):
        assert isinstance(amount, Money)
        drawn.append(EXPONENTS[amount.currency])

    collect()

    assert set(drawn) == set(BY_EXPONENT) == {0, 2, 3, 4}
    for exponent in BY_EXPONENT:
        assert drawn.count(exponent) >= len(drawn) // 20, (exponent, len(drawn))

    # The classes are derived from the module's table, so neither side can drift alone: a code
    # added to `EXPONENTS` lands in a class and stays inside the generated space.
    assert {code for codes in BY_EXPONENT.values() for code in codes} == set(EXPONENTS)


def test_the_one_per_class_amounts_render_differently_from_each_other():
    """The same minor-unit count, four currencies, four different texts (R6.4).

    This is Property 8's claim reduced to one line: 1234 minor units is 1,234 whole yen, 12.34
    rupees, 1.234 dinars and 0.1234 CLF units. The text is a function of the count *and* the
    recorded exponent, and every one of these round-trips to the count it started from.
    """
    texts = [format_money(amount) for amount in ONE_PER_CLASS]
    assert texts == ["1,234 JPY", "12.34 INR", "1.234 BHD", "0.1234 CLF"]
    assert len(set(texts)) == len(texts)
    assert [parse_money(text) for text in texts] == list(ONE_PER_CLASS)
