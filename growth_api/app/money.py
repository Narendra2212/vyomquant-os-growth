"""Money_Amount: minor-unit integers, ISO 4217 exponents, canonical text.

Requirements 6.1, 6.3, 6.4, 6.5 and 6.8. A Money_Amount is a signed count of minor units plus the
currency code that scales it, because that removes the whole defect class where a rupee value and a
paise value meet in the same expression, and because integer arithmetic keeps the commission
calculation exact up to one documented rounding step.

The rejected alternative was NUMERIC(12,2) plus a currency column: a smaller migration that leaves
existing sum() queries alone, but a fixed scale of 2 is wrong for JPY (0) and for BHD (3), and
wrong silently — a BHD amount loses its third decimal on insert with no error. This feature exists
partly so USD revenue and INR payouts can coexist without a silent unit error, so a representation
that can produce one was not acceptable.

Standard library only, and nothing from the app. Every money path imports this module — ingest, fx,
the commission engine, the payout engine, the creator portal — so one app import here would start
closing cycles through modules that reach `db`. Keeping it a leaf is the reason it can be imported
from anywhere without thought.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext

#: ISO 4217 decimal exponents: the power of ten that turns minor units into major units.
#: This table is also the currency validity test (R6.3), which is why it holds every active code
#: and not just the ones this business bills in: "ZZZ" is three letters and not a currency, so
#: membership, not shape, is what a code has to satisfy.
#: Codes with no minor unit at all — XXX, XTS, XDR, the precious metals — are deliberately absent.
#: An amount in them has no minor-unit integer, so admitting one would make the exponent a lie.
_WHOLE_UNITS = (
    "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI", "VND",
    "VUV", "XAF", "XOF", "XPF",
)
_HUNDREDTHS = (
    "AED", "AFN", "ALL", "AMD", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM", "BBD", "BDT", "BGN",
    "BMD", "BND", "BOB", "BOV", "BRL", "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHE",
    "CHF", "CHW", "CNY", "COP", "COU", "CRC", "CUP", "CVE", "CZK", "DKK", "DOP", "DZD", "EGP",
    "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP", "GMD", "GTQ", "GYD", "HKD",
    "HNL", "HTG", "HUF", "IDR", "ILS", "INR", "IRR", "JMD", "KES", "KGS", "KHR", "KPW", "KYD",
    "KZT", "LAK", "LBP", "LKR", "LRD", "LSL", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP",
    "MRU", "MUR", "MVR", "MWK", "MXN", "MXV", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR",
    "NZD", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "QAR", "RON", "RSD", "RUB", "SAR", "SBD",
    "SCR", "SDG", "SEK", "SGD", "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SVC", "SYP", "SZL",
    "THB", "TJS", "TMT", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "USD", "USN", "UYU", "UZS",
    "VED", "VES", "WST", "XCD", "XCG", "YER", "ZAR", "ZMW", "ZWG",
)
_THOUSANDTHS = ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND")
_TEN_THOUSANDTHS = ("CLF", "UYW")

EXPONENTS: dict[str, int] = {
    **dict.fromkeys(_WHOLE_UNITS, 0),
    **dict.fromkeys(_HUNDREDTHS, 2),
    **dict.fromkeys(_THOUSANDTHS, 3),
    **dict.fromkeys(_TEN_THOUSANDTHS, 4),
}

#: Display glyphs for pages (R6.8). Never read for meaning, because a symbol cannot carry one:
#: ¥ is both CNY and JPY, ₨ is three currencies and $ is a dozen. That ambiguity is the reason
#: the canonical text in format_money carries the code instead.
#: Only currencies worth a glyph are listed; display() falls back to the code for the rest.
SYMBOLS: dict[str, str] = {
    "INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "CNY": "¥", "KRW": "₩",
    "NGN": "₦", "PHP": "₱", "THB": "฿", "VND": "₫", "ILS": "₪", "RUB": "₽", "TRY": "₺",
    "UAH": "₴", "KZT": "₸", "BDT": "৳", "PKR": "₨", "LKR": "₨", "NPR": "₨",
}

#: Characters parse_money deletes before reading a number, so that display() output is tolerated.
#: Built by filtering rather than from SYMBOLS wholesale: a symbol added later that contains a
#: digit separator (AED's "د.إ") must not teach the parser to drop a decimal point, and one made
#: of letters ("Rp", "A$") must not teach it to read "R1234" as a number.
_SYMBOL_CHARS = "".join(
    sorted({c for symbol in SYMBOLS.values() for c in symbol if not c.isalnum() and c not in ".,-+"})
)
_DROP_SYMBOLS = str.maketrans("", "", _SYMBOL_CHARS)

#: A signed decimal number, after grouping separators and symbols are gone.
_NUMBER = re.compile(r"^(?P<sign>[-+]?)(?P<whole>\d+)(?:\.(?P<fraction>\d+))?$")

#: Working precision for the three arithmetic paths. The default 28 digits is not enough: a signed
#: 64-bit minor-unit count is 19 digits on its own and a rate contributes more, and a context
#: rounding part-way through a multiplication would make this module disagree with PostgreSQL's
#: round(numeric) on amounts the migration has to reproduce exactly.
_PRECISION = 60

#: Longest untrusted value echoed into an exception message. These messages reach logs and, through
#: Event_Ingest, HTTP 422 bodies; a webhook can send a megabyte of text where a code belongs.
_MAX_ECHO = 24


class BadCurrency(ValueError):
    """Raised when a currency code is not in the ISO 4217 table this module carries (R6.3)."""


class BadMoneyText(ValueError):
    """Raised when text cannot be read as a Money_Amount.

    Raising is the point: a parser that returned zero for text it did not understand would turn a
    malformed amount into a silently wrong balance.
    """


@dataclass(frozen=True, slots=True)
class Money:
    """A monetary value: a signed count of minor units and the currency that scales it (R6.1).

    Frozen because an amount that can be mutated in place is an amount whose audit trail lies, and
    because a hashable Money can be a dict key in reconciliation code.
    """

    minor: int        # signed; negative for a clawback adjustment
    currency: str     # a code present in EXPONENTS

    def __post_init__(self) -> None:
        # R6.3 is a rejection requirement, so make it structural rather than a check each caller
        # has to remember: no Money with an unknown currency can be constructed anywhere in the
        # app, which is what makes every later EXPONENTS[...] lookup safe without a second guard.
        parse_currency(self.currency)
        # A Decimal or a float here would survive every operation below and only surface as a
        # wrong number, which is precisely the unit error this type exists to prevent.
        if not isinstance(self.minor, int) or isinstance(self.minor, bool):
            raise TypeError("minor must be an int count of minor units, not " + type(self.minor).__name__)


def _echo(value: object) -> str:
    """A bounded repr of an untrusted value, for exception messages."""
    text = repr(value)
    return text if len(text) <= _MAX_ECHO else text[:_MAX_ECHO] + "..."


def _finite(value: Decimal | int | str, what: str) -> Decimal:
    """Coerce to a finite Decimal, refusing a float.

    A float amount or rate is the other half of the defect class this module removes: 0.1 is not
    0.1 in binary, so a tie that exists only after the conversion would round one way here and the
    other way in SQL. Callers hold Decimals already — AFF_TIERS, rate_override, the FX record.
    """
    if isinstance(value, float):
        raise TypeError(what + " must be a Decimal, not a float")
    try:
        number = Decimal(value)
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise ValueError(what + " is not a number: " + _echo(value)) from exc
    if not number.is_finite():
        raise ValueError(what + " must be a finite number, not " + _echo(value))
    return number


def _round_minor(*factors: Decimal, shift: int) -> int:
    """Multiply, shift by a power of ten, and round to an integer half away from zero.

    ROUND_HALF_UP in `decimal` means away from zero, not towards positive infinity, and that is
    also what PostgreSQL's round(numeric) does — so -0.5 becomes -1 on both sides of the migration
    and the Python and SQL money paths agree on negative ties as well as positive ones. It is the
    same rounding as the existing affiliates.money() helper, so the INR amounts this replaces do
    not move. Shifting by a power of ten instead of dividing by one keeps every step exact: there
    is no division anywhere in this module.
    """
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        product = Decimal(1)
        for factor in factors:
            product *= factor
        return int(product.scaleb(shift).to_integral_value(rounding=ROUND_HALF_UP))


def parse_currency(raw: str) -> str:
    """Return `raw` when it is a currency code this module knows, else raise BadCurrency (R6.3).

    Membership in EXPONENTS is the entire test, and deliberately with no normalisation. Event_Ingest
    rejects a payload currency that is not three uppercase letters in this table (R2.8), and the two
    have to accept exactly the same set — repairing "inr" or " INR " here would make this function
    admit strings the ingest path refuses. A caller holding human-entered or operator-configured
    text should upper-case it before calling.
    """
    if not isinstance(raw, str) or raw not in EXPONENTS:
        raise BadCurrency(_echo(raw) + " is not an ISO 4217 currency code")
    return raw


def from_major(value: Decimal | int | str, currency: str) -> Money:
    """Build a Money from a major-unit amount: 12.34 INR becomes 1234 paise.

    Rounds half away from zero at the currency's exponent, which makes this the Python twin of the
    migration's inr_to_minor(v) = round(v * 100) (R7.3). It rounds rather than refusing excess
    precision because its callers convert amounts that already exist: the legacy props.amount_inr
    field and the NUMERIC columns 002 left behind.
    """
    code = parse_currency(currency)
    return Money(_round_minor(_finite(value, "amount"), shift=EXPONENTS[code]), code)


def to_major(amount: Money) -> Decimal:
    """The amount in major units, as a Decimal at exactly the currency's exponent (R6.4)."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        return Decimal(amount.minor).scaleb(-EXPONENTS[amount.currency])


def _grouped(amount: Money) -> str:
    """The signed number alone, at the currency's exponent, with thousands grouping.

    Built from the integer by string surgery rather than from to_major(), because the minor-unit
    count is already exact: routing it through a Decimal quantize would add a rounding step whose
    only possible effect is to lose a digit near the 64-bit bounds.
    """
    exponent = EXPONENTS[amount.currency]
    digits = str(abs(amount.minor)).rjust(exponent + 1, "0")
    split = len(digits) - exponent
    sign = "-" if amount.minor < 0 else ""
    whole = f"{int(digits[:split]):,}"
    return f"{sign}{whole}.{digits[split:]}" if exponent else f"{sign}{whole}"


def format_money(amount: Money) -> str:
    """The canonical, round-trippable text: "1,234.56 INR" (R6.4, R6.5).

    The code is a suffix and the symbol is absent, because the symbol is the part that cannot be
    read back. parse_money recovers the exponent from this code rather than guessing it from the
    digits, so "1,234 JPY" at exponent 0, "1.234 BHD" at exponent 3 and "-1,234.56 INR" all
    round-trip through the same two lines of code with no special case.
    """
    return f"{_grouped(amount)} {amount.currency}"


def parse_money(text: str) -> Money:
    """Read format_money output back into the same Money (R6.5).

    The currency code decides the exponent, so the number of fractional digits in the text is
    checked against that code rather than trusted: "1.234 INR" is refused, because quietly keeping
    two of those three digits is exactly the silent loss this representation exists to prevent.
    Grouping separators are stripped instead of validated — their placement is a locale habit, the
    Indian 1,23,456 grouping among them, and carries no information that the digits do not.

    An unreadable number raises BadMoneyText and an unknown or missing code raises BadCurrency, so
    Event_Ingest can tell a malformed amount from an unsupported currency (R2.8); a caller that
    wants neither distinction catches ValueError, which both are.
    """
    if not isinstance(text, str):
        raise BadMoneyText("money text must be a string, not " + type(text).__name__)
    head, _, trailing = text.strip().rpartition(" ")
    code = parse_currency(trailing)
    number = head.strip().translate(_DROP_SYMBOLS).replace(",", "")
    matched = _NUMBER.match(number)
    if not matched:
        raise BadMoneyText(_echo(text) + " is not a money amount")
    exponent = EXPONENTS[code]
    fraction = matched["fraction"] or ""
    if len(fraction) > exponent:
        raise BadMoneyText(
            _echo(text) + " carries more fractional digits than " + code + " has minor units"
        )
    minor = int(matched["whole"] + fraction.ljust(exponent, "0"))
    return Money(-minor if matched["sign"] == "-" else minor, code)


def display(amount: Money) -> str:
    """Page text: the symbol where one exists, the number, and the currency code (R6.8).

    The code stays even beside a symbol. A creator reading a payout statement in a system that
    holds both USD and INR needs to know which "$" they are looking at, and keeping the code means
    parse_money tolerates this text too — though only format_money output is promised to
    round-trip, since a currency without a glyph displays identically either way.
    """
    symbol = SYMBOLS.get(amount.currency, "")
    number = _grouped(amount)
    if symbol and number.startswith("-"):
        # The sign belongs outside the symbol: -₹5 reads as a debit, ₹-5 reads as a typo.
        return f"-{symbol}{number[1:]} {amount.currency}"
    return f"{symbol}{number} {amount.currency}"


def percent_of(amount: Money, rate: Decimal) -> Money:
    """`rate` percent of `amount`, in the same currency, rounded half away from zero.

    `rate` is a percentage and not a fraction: 20 means 20%, matching AFF_TIERS, affiliates'
    rate_override and REF_USER_RATE_PCT, and matching the existing
    money(Decimal(amount_inr) * rate / 100) to the paise so the multi-currency path does not
    restate any commission the INR path already computed.
    """
    return Money(
        _round_minor(Decimal(amount.minor), _finite(rate, "rate"), shift=-2), amount.currency
    )


def convert(amount: Money, rate: Decimal, to_currency: str) -> Money:
    """`amount` converted at `rate`, where one unit of its currency buys `rate` units of the target.

    One rounding step, here. The commission engine applies the commission rate first and converts
    the result — rate-then-convert — so `rate_pct × base` stays in the currency the creator's
    contract is written against, and the stored source and settlement amounts stay consistent with
    the single stored Fx_Rate_Record.

    A non-positive rate is refused rather than carried: zero would silently produce a zero
    commission and a negative rate would silently invert one.
    """
    code = parse_currency(to_currency)
    multiplier = _finite(rate, "rate")
    if multiplier <= 0:
        raise ValueError("an exchange rate must be positive, not " + _echo(rate))
    return Money(
        _round_minor(Decimal(amount.minor), multiplier,
                     shift=EXPONENTS[code] - EXPONENTS[amount.currency]),
        code,
    )
