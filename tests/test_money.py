"""Unit tests for growth_api/app/money.py (spec task 2.1).

Requirements 6.1, 6.3, 6.4, 6.5 and 6.8. Hand-picked values only: Property 8 (task 2.3) covers the
round trip across the whole input space, so what is worth pinning here is the examples the design
names — "1,234.56 INR", "1,234 JPY", "1.234 BHD" — the rounding ties that have to match
PostgreSQL, and the rejections, which a round-trip property cannot see.
"""
from decimal import ROUND_HALF_UP, Decimal

import pytest

from growth_api.app import money
from growth_api.app.money import Money


class TestCanonicalText:
    """format_money renders at the recorded exponent, with the code as a suffix (R6.4)."""

    @pytest.mark.parametrize("amount,text", [
        (Money(123456, "INR"), "1,234.56 INR"),
        (Money(-123456, "INR"), "-1,234.56 INR"),
        (Money(5, "INR"), "0.05 INR"),
        (Money(0, "INR"), "0.00 INR"),
        (Money(1234, "JPY"), "1,234 JPY"),      # exponent 0: no point, grouping still applies
        (Money(0, "JPY"), "0 JPY"),
        (Money(1234, "BHD"), "1.234 BHD"),      # exponent 3
        (Money(1234, "CLF"), "0.1234 CLF"),     # exponent 4
    ])
    def test_renders_at_the_currency_exponent(self, amount, text):
        assert money.format_money(amount) == text

    def test_fractional_digit_count_is_the_exponent(self):
        for code, exponent in (("JPY", 0), ("USD", 2), ("BHD", 3), ("CLF", 4)):
            rendered = money.format_money(Money(1, code)).removesuffix(" " + code)
            _, _, fraction = rendered.partition(".")
            assert len(fraction) == exponent


class TestRoundTrip:
    """parse_money(format_money(m)) == m, with the exponent taken from the code (R6.5)."""

    @pytest.mark.parametrize("amount", [
        Money(123456, "INR"),
        Money(-123456, "INR"),
        Money(0, "INR"),
        Money(1234, "JPY"),
        Money(-1, "JPY"),
        Money(1234, "BHD"),
        Money(-9223372036854775808, "INR"),     # the signed 64-bit bounds the column holds
        Money(9223372036854775807, "BHD"),
    ])
    def test_canonical_text_round_trips(self, amount):
        assert money.parse_money(money.format_money(amount)) == amount

    @pytest.mark.parametrize("text,amount", [
        ("1234 JPY", Money(1234, "JPY")),       # ungrouped: grouping carries no information
        ("1.234 BHD", Money(1234, "BHD")),
        ("-1,234.56 INR", Money(-123456, "INR")),
        ("+1,234.56 INR", Money(123456, "INR")),
        ("1.5 INR", Money(150, "INR")),         # a short fraction is padded, not misread
        ("1,23,456.78 INR", Money(12345678, "INR")),   # lakh grouping parses like any other
    ])
    def test_reads_text_the_formatter_need_not_have_written(self, text, amount):
        assert money.parse_money(text) == amount

    @pytest.mark.parametrize("amount", [
        Money(123456, "INR"),                   # has a glyph
        Money(-123456, "INR"),
        Money(100, "CHF"),                      # has none, so display() is the canonical text
    ])
    def test_display_output_is_tolerated(self, amount):
        assert money.parse_money(money.display(amount)) == amount


class TestDisplay:
    """display shows a symbol where one exists and the code either way (R6.8)."""

    @pytest.mark.parametrize("amount,text", [
        (Money(123456, "INR"), "\u20b91,234.56 INR"),
        (Money(-123456, "INR"), "-\u20b91,234.56 INR"),
        (Money(100, "CHF"), "1.00 CHF"),
    ])
    def test_symbol_then_number_then_code(self, amount, text):
        assert money.display(amount) == text

    def test_every_amount_carries_a_code_or_a_symbol(self):
        for code in money.EXPONENTS:
            rendered = money.display(Money(1, code))
            assert code in rendered or money.SYMBOLS.get(code, "\0") in rendered


class TestRejections:
    """A Money_Amount cannot exist with an unknown currency, and bad text never reads as zero."""

    @pytest.mark.parametrize("raw", ["ZZZ", "inr", " INR", "INR ", "IN", "INRA", "", None, 356])
    def test_parse_currency_admits_only_table_members(self, raw):
        with pytest.raises(money.BadCurrency):
            money.parse_currency(raw)

    def test_parse_currency_returns_a_known_code(self):
        assert money.parse_currency("INR") == "INR"

    @pytest.mark.parametrize("currency", ["ZZZ", "inr", ""])
    def test_money_refuses_an_unknown_currency(self, currency):
        with pytest.raises(money.BadCurrency):
            Money(100, currency)

    @pytest.mark.parametrize("minor", [Decimal("1.5"), 1.5, "100", None])
    def test_money_refuses_a_minor_that_is_not_an_int(self, minor):
        with pytest.raises(TypeError):
            Money(minor, "INR")

    @pytest.mark.parametrize("text", [
        "", "   ", "INR", "1,234.56", "abc INR", "1,234.56 ZZZ", "lots of words INR",
        "1.234 INR",                            # more digits than INR has minor units
        "1.23 JPY",                             # JPY has none at all
        None,
    ])
    def test_parse_money_raises_rather_than_returning_zero(self, text):
        with pytest.raises(ValueError):         # BadMoneyText or BadCurrency, both ValueError
            money.parse_money(text)

    def test_from_major_refuses_a_float(self):
        with pytest.raises(TypeError):
            money.from_major(0.1, "INR")


class TestRounding:
    """One rounding step, half away from zero, the same on both signs (R7.3)."""

    @pytest.mark.parametrize("value,minor", [
        ("12.34", 1234),
        ("12.345", 1235),                       # positive tie rounds away from zero
        ("-12.345", -1235),                     # and so does the negative one
        ("-0.005", -1),
        ("0", 0),
    ])
    def test_from_major_matches_round_of_value_times_100(self, value, minor):
        assert money.from_major(Decimal(value), "INR") == Money(minor, "INR")

    @pytest.mark.parametrize("minor,rate,expected", [
        (100000, Decimal("20"), 20000),         # 1000.00 INR at 20%
        (5, Decimal("10"), 1),                  # 0.5 paise: away from zero
        (-5, Decimal("10"), -1),                # the negative tie PostgreSQL also rounds to -1
        (333, Decimal("33.33"), 111),
    ])
    def test_percent_of_rounds_half_away_from_zero(self, minor, rate, expected):
        assert money.percent_of(Money(minor, "INR"), rate) == Money(expected, "INR")

    @pytest.mark.parametrize("amount_inr,rate", [
        ("1999.99", Decimal("20")), ("4999.50", Decimal("30")), ("1.05", Decimal("40")),
    ])
    def test_percent_of_agrees_with_the_existing_inr_helper(self, amount_inr, rate):
        # The formula affiliates.money(Decimal(amount_inr) * rate / 100) computes today. Inlined
        # rather than imported so this test does not pull in FastAPI and a database handle.
        rupees = (Decimal(amount_inr) * rate / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        assert money.percent_of(money.from_major(Decimal(amount_inr), "INR"), rate) == Money(
            int(rupees.scaleb(2)), "INR"
        )


class TestConvert:
    """convert crosses exponents through the stored rate, and refuses a rate that cannot be one."""

    @pytest.mark.parametrize("amount,rate,code,expected", [
        (Money(10000, "USD"), Decimal("83.50"), "INR", Money(835000, "INR")),
        (Money(1000, "JPY"), Decimal("0.55"), "INR", Money(55000, "INR")),      # 0 -> 2
        (Money(123456, "INR"), Decimal("1.75"), "JPY", Money(2160, "JPY")),     # 2 -> 0
        (Money(123456, "INR"), Decimal("1"), "INR", Money(123456, "INR")),
    ])
    def test_converts_at_the_target_exponent(self, amount, rate, code, expected):
        assert money.convert(amount, rate, code) == expected

    def test_rate_then_convert_is_one_rounding_step_each(self):
        # The order the design fixes: the commission rate applies in the creator's own currency,
        # and only the result crosses into Settlement_Currency.
        payment = Money(9999, "USD")                       # 99.99 USD
        commission = money.percent_of(payment, Decimal("30"))
        assert commission == Money(3000, "USD")            # 29.997 -> 30.00 USD
        assert money.convert(commission, Decimal("83.50"), "INR") == Money(250500, "INR")

    @pytest.mark.parametrize("rate", [Decimal("0"), Decimal("-1")])
    def test_refuses_a_rate_that_would_zero_or_invert_the_amount(self, rate):
        with pytest.raises(ValueError):
            money.convert(Money(100, "USD"), rate, "INR")


class TestTable:
    """The exponent table is the currency contract the rest of the feature reads (R6.3)."""

    def test_holds_the_four_exponent_classes(self):
        assert money.EXPONENTS["INR"] == 2
        assert money.EXPONENTS["USD"] == 2
        assert money.EXPONENTS["JPY"] == 0
        assert money.EXPONENTS["BHD"] == 3
        assert money.EXPONENTS["CLF"] == 4

    def test_every_code_is_three_uppercase_letters(self):
        assert all(len(c) == 3 and c.isascii() and c.isalpha() and c.isupper()
                   for c in money.EXPONENTS)

    def test_every_symbol_belongs_to_a_known_currency(self):
        assert set(money.SYMBOLS) <= set(money.EXPONENTS)

    def test_the_module_imports_nothing_from_the_app(self):
        # The import boundary is what keeps money.py usable from every other module without
        # closing a cycle through db. Asserted on the source so a later edit has to break it here.
        source = __import__("pathlib").Path(money.__file__).read_text(encoding="utf-8")
        assert "from ." not in source and "from growth_api" not in source
