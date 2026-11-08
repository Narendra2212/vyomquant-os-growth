"""Fx_Rate_Record: the rate one currency pair was *published* at on one day, cached and attributed.

Requirement 6.6. `rate_for(base, quote, on)` answers with an `FxRate` or raises `RateUnavailable`,
and it has exactly one job beyond fetching a number: to make the stored record true later. Two
decisions carry that.

**The returned publication date is recorded, never the requested one.** Frankfurter answers a
request for a date the European Central Bank did not publish on -- a Saturday, a Sunday, a TARGET
holiday -- with the rates published on or before it, and says which day those are in its `date`
field. Confirmed by hand against the live service:

    GET /v1/2024-01-06?base=USD&symbols=INR   (a Saturday)
    {"amount":1.0,"base":"USD","date":"2024-01-05","rates":{"INR":83.15}}

So `rate_date` and `observed_at` both come from that `date` field. Storing the requested Saturday
would have the cache claim a rate was published on a day the ECB published nothing, and a later
reconciliation against the provider would disagree for a reason nobody could reconstruct -- the
provider would answer the Saturday query with a Friday date for ever, while the row said Saturday.
`009_fx_and_crm.sql` says the same thing about the column it keyed the table on.

**The cache is consulted before any HTTP call is attempted, and a hit issues no request at all.**
That is what lets the multi-currency tests of R22.4 run with no network by seeding `fx_rates`
(R6.6, R22.4), and it is why `rate_for` reads `_cached` first and reaches `_fetch` only on a miss.
It is also the determinism guarantee: one lookup per `(base, quote, rate_date)` serves every
commission for that pair and day, so two commissions against the same day cannot be computed from
two different numbers.

### Nothing is ever substituted for a missing rate

Every failure is `RateUnavailable`: unreachable, timed out, non-2xx, the pair absent from the
response, and a rate that is zero, negative or non-numeric. There is deliberately no default rate,
no "last known" fallback and no backward search of the cache for the most recent row. A stale or
guessed rate becomes a number a creator is paid on and that nobody re-examines; the Commission
Engine instead defers the payment with reason `fx_unavailable` and the hourly retry picks it up,
which is visible, retryable and cannot be quietly wrong.

The cache is therefore read by the **full key** -- the requested day, exactly -- and not by a
`rate_date <= on` range scan. That scan is the cheap way to make a weekend request hit the cache,
and it is the same statement as "serve a two-month-old rate when nothing newer is cached". A
weekend request that misses costs one HTTP call and stores the truth; the collapse the primary key
intends (several requested dates mapping onto one published Friday row) happens on write.

### Why the rate guard is duplicated in the table

`_positive_rate` refuses a zero, negative or non-numeric rate here, and `fx_rates_rate_check`
refuses one again in the database. The redundancy is deliberate and the table is the last line of
defence: a zero rate produces a zero commission and a negative one produces a sign-flipped
commission, and both arrive looking like arithmetic rather than like an error. The CHECK also
catches what this module cannot -- a rate too small for `NUMERIC(20,10)`, which rounds to zero on
insert -- so `_store` turns a refused write into `RateUnavailable` rather than letting a database
error escape as a 500 on the ingest path.

### Failure text cannot carry a secret, an origin or a response body

`RateUnavailable` takes a `safe.Reason` and not a message, so the text the Commission Engine writes
into `deferred_commissions.last_error` is built by `safe.safe_detail` and has no free-form input to
leak a URL, an API key or a provider response into (R8.2, R8.3). The transport mirrors
`integrations.py` -- `urllib` through a one-shot opener that refuses a cross-host redirect, a
bounded read and a short timeout -- rather than importing from it: that module is the admin
connector router and reaches `fastapi`, the registry and the action catalog, and the commission
path has no business importing any of it.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal

import psycopg

from . import money, safe
from .db import q

#: The keyless default source: Frankfurter, which republishes the ECB's daily reference rates.
#: Overridden by FX_RATE_BASE_URL, so moving to another provider that speaks the same shape is
#: configuration rather than code.
DEFAULT_BASE_URL = "https://api.frankfurter.dev"

#: Upstream publisher of the numbers, recorded in `fx_rates.source` after the answering host.
UPSTREAM = "ecb"

#: Seconds before an FX lookup gives up and the commission defers. Four, matching the read-only
#: probe in `integrations.py` and deliberately short: this call sits on the payment-ingest path, so
#: failing fast and deferring beats holding the request open. The cache means it happens at most
#: once per pair per published day.
TIMEOUT_SECONDS = 4

#: Largest response body read, in bytes. A rate document is about seventy bytes; the bound is the
#: same 64 KiB `ingest.py` uses, so a provider answering with something enormous cannot be the
#: reason this process runs out of memory.
MAX_BODY = 65536

#: Sent on every request. No credential by default -- Frankfurter needs none -- and the bearer
#: header is added only when FX_RATE_API_KEY holds a value.
_HEADERS = {"Accept": "application/json", "User-Agent": "VyomQuant-GrowthOS/1.0"}

#: The five columns an Fx_Rate_Record is made of, in one place so the read, the insert's RETURNING
#: clause and the re-read after a conflict cannot drift apart.
_COLUMNS = "base, quote, rate_date, rate, source, observed_at"


class RateUnavailable(Exception):
    """No usable rate for this pair and day, for any of the five reasons (R6.6).

    It takes a `safe.Reason` and not a message, which is the whole point: a caller that records
    this failure -- `deferred_commissions.last_error`, a log line, an operator-facing page -- is
    handed text built by `safe.safe_detail` from a closed vocabulary, an exception *type*, an
    integer status and configuration variable *names*. There is no parameter through which a URL,
    an API key or a provider response body could reach that text (R8.2, R8.3).

    `reason` and `http_status` stay available as attributes so a caller can branch on the kind of
    failure without parsing the sentence.
    """

    def __init__(
        self,
        reason: safe.Reason,
        *,
        exception: BaseException | type[BaseException] | None = None,
        http_status: int | None = None,
        check_vars: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            safe.safe_detail(
                reason, exception=exception, http_status=http_status, check_vars=check_vars
            )
        )
        self.reason = reason
        self.http_status = http_status


@dataclass(frozen=True, slots=True)
class FxRate:
    """One published rate, with the attribution that lets it be checked against the source later.

    Frozen, like `money.Money`: a rate that can be mutated in place is a rate whose audit trail
    lies, and the commission row carries a copy of these fields precisely so it still explains
    itself after a correction here (R10.7).
    """

    base: str              # ISO 4217; 1 base = rate quote
    quote: str
    rate: Decimal          # positive and finite
    source: str            # the host that answered and its upstream, e.g. "api.frankfurter.dev/ecb"
    observed_at: datetime  # the publication date the source returned, as an aware timestamp
    rate_date: date        # the publication date the source returned, never the date requested

    def __post_init__(self) -> None:
        # Structural, for the same reason `Money.__post_init__` is: every later reader of this
        # record -- `money.convert`, the commission row, a reconciliation query -- would otherwise
        # have to re-check these, and a record that fails one of them is not a rate but a bug.
        money.parse_currency(self.base)
        money.parse_currency(self.quote)
        if not isinstance(self.rate, Decimal) or not self.rate.is_finite() or self.rate <= 0:
            raise ValueError("an exchange rate must be a positive finite Decimal")
        if not isinstance(self.rate_date, date) or isinstance(self.rate_date, datetime):
            raise TypeError("rate_date is the publication date, not a timestamp")
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None:
            raise TypeError("observed_at must be an aware datetime")


def _env(name: str) -> str:
    """Read one configuration variable, per call. The house style in `integrations.py`.

    Per call rather than at import, so a deployment that edits FX_RATE_BASE_URL is one restart of
    the process away from using it rather than one rebuild, and so a test can set it with
    `patch.dict(os.environ, ...)`.
    """
    return os.getenv(name, "").strip()


def _safe_base(raw: str) -> str:
    """Accept only an origin URL: no embedded credentials, path, query or fragment.

    The same predicate as `integrations._safe_base`, and a copy rather than an import for the
    reason in the module docstring. It is what makes appending "/v1/<date>" below safe: a
    configured value carrying its own path or query could otherwise move the request somewhere
    this module did not intend, and a value carrying `user:pass@` would put a credential in a URL.
    """
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        # Force an invalid port to raise here rather than during request construction.
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    if (
        parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        return ""
    return raw.rstrip("/")


class _NoCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect that leaves the configured origin.

    Following one would send the bearer token from FX_RATE_API_KEY to a host the operator never
    configured, and would let whatever answered there decide a commission.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener():
    """The single place this module's outbound request gets an opener, so tests can bind a stub."""
    return urllib.request.build_opener(_NoCrossHostRedirect)


def _positive_rate(value: object) -> Decimal:
    """A positive, finite Decimal, or `RateUnavailable` (R6.6).

    Half of the guard the table's `fx_rates_rate_check` completes. Zero and negative are refused
    for the reason the migration gives: a zero rate silently produces a zero commission and a
    negative one silently inverts the sign, and neither looks like an error downstream.

    A float is converted through `str` and never through `Decimal(float)`. `json.loads` is called
    with `parse_float=Decimal` below, so a real response never takes that path at all, but the
    distinction is the one `money._finite` exists to enforce: `Decimal(83.15)` carries binary noise
    into a money calculation, while `Decimal(str(83.15))` is the number the provider wrote.
    """
    if value is None or isinstance(value, (bool, dict, list)):
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, check_vars=("FX_RATE_BASE_URL",)
        )
    try:
        rate = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, exception=exc, check_vars=("FX_RATE_BASE_URL",)
        ) from None
    if not rate.is_finite() or rate <= 0:
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, check_vars=("FX_RATE_BASE_URL",)
        )
    return rate


def _record(row: dict) -> FxRate:
    """Build an `FxRate` from an `fx_rates` row.

    The rate is re-checked on the way out rather than trusted. The CHECK makes that redundant
    today, which is the point: a row written before the constraint existed, or by a path that
    dropped it, must not become a zero commission because this side assumed the database had
    already refused it.
    """
    return FxRate(
        base=row["base"],
        quote=row["quote"],
        rate=_positive_rate(row["rate"]),
        source=row["source"],
        observed_at=row["observed_at"],
        rate_date=row["rate_date"],
    )


def _cached(base: str, quote: str, rate_date: date) -> FxRate | None:
    """The stored record for this pair and published day, or None.

    Read by the full primary key. See the module docstring for why there is no backward search:
    the cheap way to make a weekend request hit the cache is also the way to serve a stale rate.

    A failure here -- no `fx_rates` table, no database -- is deliberately *not* turned into
    `RateUnavailable`. It is a deployment fault rather than a provider gap, and deferring the
    commission would hide it behind an hourly retry that could never succeed.
    """
    rows = q(
        "SELECT " + _COLUMNS + " FROM fx_rates WHERE base = %s AND quote = %s AND rate_date = %s",
        (base, quote, rate_date),
    )
    return _record(rows[0]) if rows else None


def _origin() -> str:
    """The configured origin, or `RateUnavailable` naming the variable to fix."""
    origin = _safe_base(_env("FX_RATE_BASE_URL") or DEFAULT_BASE_URL)
    if not origin:
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, check_vars=("FX_RATE_BASE_URL",)
        )
    return origin


def _http_failure(status: int) -> RateUnavailable:
    """Map a non-2xx status onto the closest reason, and name the variable worth checking."""
    if status in (401, 403):
        return RateUnavailable(
            safe.Reason.AUTH_REJECTED, http_status=status, check_vars=("FX_RATE_API_KEY",)
        )
    if status == 429:
        return RateUnavailable(safe.Reason.RATE_LIMITED, http_status=status)
    if status == 404:
        # Frankfurter answers 404 for a date outside its series. Not a credential problem and not
        # unreachable: the origin answered, and the path it was asked for does not exist there.
        return RateUnavailable(
            safe.Reason.ENDPOINT_MISMATCH, http_status=status, check_vars=("FX_RATE_BASE_URL",)
        )
    return RateUnavailable(
        safe.Reason.HTTP_ERROR, http_status=status, check_vars=("FX_RATE_BASE_URL",)
    )


def _published(raw: bytes, quote: str) -> tuple[date, Decimal]:
    """Read the publication date and the rate for `quote` out of a response body.

    `parse_float=Decimal` is what keeps the number exact: the decoder would otherwise hand back a
    binary float for `83.15`, and the conversion back to Decimal is the silent-precision step
    `money.py` refuses.

    Every unreadable shape is one failure -- a body that is not JSON, not an object, carries no
    usable `date`, or carries no entry for `quote` -- because the Commission Engine does the same
    thing with all of them, and distinguishing them in operator text would mean describing the
    response, which `safe.py` forbids.
    """
    try:
        payload = json.loads(raw.decode("utf-8"), parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, exception=exc, check_vars=("FX_RATE_BASE_URL",)
        ) from None
    if not isinstance(payload, dict):
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, check_vars=("FX_RATE_BASE_URL",)
        )
    published = payload.get("date")
    try:
        rate_date = date.fromisoformat(published)
    except (TypeError, ValueError) as exc:
        # The returned date is not optional. Without it there is nothing to key the row on except
        # the requested date, which is exactly the lie this module exists to avoid.
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, exception=exc, check_vars=("FX_RATE_BASE_URL",)
        ) from None
    rates = payload.get("rates")
    if not isinstance(rates, dict) or quote not in rates:
        raise RateUnavailable(
            safe.Reason.CONFIGURATION_ERROR, check_vars=("FX_RATE_BASE_URL",)
        )
    return rate_date, _positive_rate(rates[quote])


def _fetch(base: str, quote: str, on: date) -> tuple[date, Decimal, str]:
    """Ask the configured source for `base`/`quote` on `on`; return what it published.

    Reached only on a cache miss. Returns the *returned* publication date, the rate, and the source
    identifier -- the answering host plus its upstream, so two rows for one day from two providers
    stay two distinguishable claims (`009_fx_and_crm.sql`). The identifier is derived from the
    configured host rather than being the constant `"frankfurter.dev/ecb"` the design wrote as an
    example: the host is configuration, and a constant would attribute a self-hosted or alternate
    provider's numbers to a provider that never published them.
    """
    origin = _origin()
    query = urllib.parse.urlencode({"base": base, "symbols": quote})
    url = origin + "/v1/" + on.isoformat() + "?" + query
    headers = dict(_HEADERS)
    key = _env("FX_RATE_API_KEY")
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_opener()
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            # urllib already raises for a non-2xx, so this only bites a transport that answers
            # without raising -- a stub, or a handler chain someone changes later.
            status = getattr(response, "status", 200)
            raw = response.read(MAX_BODY)
    except urllib.error.HTTPError as exc:
        # Must precede URLError: HTTPError is one. This is the non-2xx branch.
        raise _http_failure(exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Unreachable and timed out arrive here, and are one failure: no answer came back.
        raise RateUnavailable(
            safe.Reason.UNREACHABLE, exception=exc, check_vars=("FX_RATE_BASE_URL",)
        ) from None
    except Exception as exc:
        # Nothing from the transport may escape as free text; the type name is all that is kept.
        raise RateUnavailable(
            safe.Reason.UNREACHABLE, exception=exc, check_vars=("FX_RATE_BASE_URL",)
        ) from None
    if not 200 <= status < 300:
        raise _http_failure(status)
    rate_date, rate = _published(raw, quote)
    host = urllib.parse.urlsplit(origin).hostname or ""
    return rate_date, rate, host + "/" + UPSTREAM


def _store(base: str, quote: str, rate_date: date, rate: Decimal, source: str) -> FxRate:
    """Cache what was published and return the record that is now stored.

    `ON CONFLICT DO NOTHING` and then a read of the stored row, rather than an upsert, so the first
    observation of a published day wins. That is the determinism half of R6.6: a provider revising
    a rate mid-day must not make two commissions for the same pair and day disagree, and a
    deliberate correction is an `UPDATE` of the one row, which the primary key guarantees exists.
    It is also what makes the weekend collapse coherent -- a Saturday and a Sunday request both
    resolve to the already-cached Friday row and return the number every earlier commission used.

    `observed_at` is the returned publication date at midnight UTC. The provider states a date and
    no time, so the timestamp carries that date and a zero time rather than inventing the ECB's
    "around 16:00 CET", which would claim a precision the response does not have. Both fields
    therefore derive from the same returned value; `fetched_at` defaults to `now()` and is the only
    column that records when this side called.

    `rate_date` stays the authority for *which day* a rate belongs to, and it is a DATE for that
    reason. A `timestamptz` renders in the reading session's zone -- the test cluster reads this
    midnight back as 05:30 IST, and a session west of UTC would render it on the previous calendar
    day -- so `observed_at::date` is not a substitute for the keyed column.

    A refused write becomes `RateUnavailable`. The case that matters is a rate too small for
    `NUMERIC(20,10)`: it passes the guard above, rounds to zero on insert and is caught by
    `fx_rates_rate_check`, and a commission must defer rather than the ingest raising.
    """
    observed_at = datetime.combine(rate_date, time(0, 0), tzinfo=timezone.utc)
    try:
        rows = q(
            "INSERT INTO fx_rates (" + _COLUMNS + ")"
            " VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (base, quote, rate_date) DO NOTHING"
            " RETURNING " + _COLUMNS,
            (base, quote, rate_date, rate, source, observed_at),
        )
    except psycopg.Error as exc:
        raise RateUnavailable(safe.Reason.CONFIGURATION_ERROR, exception=exc) from None
    if rows:
        return _record(rows[0])
    stored = _cached(base, quote, rate_date)
    if stored is None:
        # The row existed for the conflict and was gone a moment later. Nothing is substituted for
        # it; the commission defers and the retry asks again.
        raise RateUnavailable(safe.Reason.CONFIGURATION_ERROR)
    return stored


def rate_for(base: str, quote: str, on: date) -> FxRate:
    """The rate for `base`/`quote` published on or before `on`, cached, or `RateUnavailable` (R6.6).

    Cache first and HTTP only on a miss, so seeding `fx_rates` is sufficient to satisfy a lookup
    and a hit issues no request at all.

    `base == quote` is refused rather than answered with 1. A commission whose source and
    settlement currencies match stores NULL in its FX columns and mirrors its amounts, so this
    function is never called for such a pair by design; answering would mean writing a row to
    `fx_rates` attributed to a provider that published nothing, which is the one thing this module
    must not do. A `datetime` is refused for a related reason: which calendar day an instant falls
    on depends on the zone it carries, and that choice belongs to the caller holding the payment
    timestamp, not to a default here.
    """
    base_code = money.parse_currency(base)
    quote_code = money.parse_currency(quote)
    if base_code == quote_code:
        raise ValueError("a currency against itself is not an exchange rate: " + base_code)
    if isinstance(on, datetime) or not isinstance(on, date):
        raise TypeError("rate_for takes the publication date to ask for, as a date")

    cached = _cached(base_code, quote_code, on)
    if cached is not None:
        return cached
    rate_date, rate, source = _fetch(base_code, quote_code, on)
    return _store(base_code, quote_code, rate_date, rate, source)
