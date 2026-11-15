"""Fx_Rate_Record lookup: every failure mode, the returned publication date, and the cache.

Feature: saas-data-integration
Validates: Requirement 6.6

Four promises the module makes that nothing else checks.

Every failure is `RateUnavailable`, and the list is closed: unreachable, timed out, non-2xx, the
pair absent from the response, and a rate that is zero, negative or non-numeric. Each is driven
through a stubbed opener, so no test here reaches the network.

The returned publication date is recorded and never the requested one. A Saturday request
answered with Friday rates has to store the Friday, because storing the Saturday would have the
cache claim a rate was published on a day the ECB published nothing.

A cached pair issues no HTTP call at all. That is what lets the multi-currency tests seed
`fx_rates` and run offline, so it is asserted by counting opener calls rather than inferred from
the returned value.

A zero rate is refused by the table as well as by the module. The module guard is bypassed
deliberately, by calling `_store` directly, because a guard that is only ever reached behind
another guard is not known to work.

Needs a database.
"""
import os
import urllib.error
from datetime import date, datetime, timezone
from decimal import Decimal

import psycopg
import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import fx, migrate, safe  # noqa: E402
from growth_api.app.db import q  # noqa: E402

#: A pair and a window chosen to stay clear of the rows other modules seed. The dates are a real
#: Friday, Saturday and Sunday, asserted below rather than asserted in a comment.
BASE = "AUD"
QUOTE = "NZD"
FRIDAY = date(2031, 3, 7)
SATURDAY = date(2031, 3, 8)
SUNDAY = date(2031, 3, 9)
ALL_DAYS = (FRIDAY, SATURDAY, SUNDAY)

#: Configured origin and credential. Distinctive strings, because the leakage test asserts their
#: absence from failure text and a realistic value would be hard to spot.
ORIGIN = "https://fx.example"
API_KEY = "fx-secret-key-value"
BODY_MARKER = "provider-body-marker"


def _body(published: str, rate: str = "1.0825", quote: str = QUOTE) -> bytes:
    """A Frankfurter-shaped response. `date` is the publication date the provider returns."""
    return ('{"amount":1.0,"base":"' + BASE + '","date":"' + published
            + '","rates":{"' + quote + '":' + rate + '}}').encode()


class _Response:
    def __init__(self, raw: bytes, status: int = 200):
        self.status = status
        self._raw = raw

    def read(self, _limit=None) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _Opener:
    """Counts calls and serves a canned result, so a cache hit is provable by calls == 0."""

    def __init__(self):
        self.calls = 0
        self.url = None
        self.headers = None
        self.result: object = _body(FRIDAY.isoformat())

    def open(self, request, timeout=None):
        self.calls += 1
        self.url = request.full_url
        self.headers = dict(request.headers)
        if isinstance(self.result, BaseException):
            raise self.result
        return _Response(self.result)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


@pytest.fixture
def opener(monkeypatch):
    """A stubbed transport, a configured origin and credential, and a clean cache window.

    Only the three rows these tests use are removed, rather than the table being truncated: the
    multi-currency commission tests seed their own rows and must not lose them to this module.
    """
    monkeypatch.setenv("FX_RATE_BASE_URL", ORIGIN)
    monkeypatch.setenv("FX_RATE_API_KEY", API_KEY)
    q("DELETE FROM fx_rates WHERE base=%s AND quote=%s AND rate_date = ANY(%s)",
      (BASE, QUOTE, list(ALL_DAYS)))
    stub = _Opener()
    monkeypatch.setattr(fx, "_build_opener", lambda: stub)
    return stub


def test_the_chosen_dates_really_are_a_friday_and_a_weekend():
    """The weekend test below means nothing if these are ordinary weekdays."""
    assert FRIDAY.weekday() == 4
    assert SATURDAY.weekday() == 5
    assert SUNDAY.weekday() == 6


@pytest.mark.parametrize("failure", [
    urllib.error.URLError(OSError(111, "Connection refused")),
    TimeoutError("timed out"),
    OSError("socket gone"),
])
def test_no_answer_at_all_is_unreachable(opener, failure):
    """R6.6. Unreachable and timed out are one failure: nothing came back."""
    opener.result = failure
    with pytest.raises(fx.RateUnavailable) as exc:
        fx.rate_for(BASE, QUOTE, FRIDAY)
    assert exc.value.reason is safe.Reason.UNREACHABLE


@pytest.mark.parametrize("status,reason", [
    (401, safe.Reason.AUTH_REJECTED),
    (403, safe.Reason.AUTH_REJECTED),
    (429, safe.Reason.RATE_LIMITED),
    (404, safe.Reason.ENDPOINT_MISMATCH),
    (500, safe.Reason.HTTP_ERROR),
    (503, safe.Reason.HTTP_ERROR),
])
def test_each_non_2xx_maps_to_its_reason(opener, status, reason):
    """R6.6. The origin answered; what it said decides the reason and the variable to check."""
    opener.result = urllib.error.HTTPError(
        ORIGIN + "/v1/x?key=" + API_KEY, status, "status line", {},
        None)
    with pytest.raises(fx.RateUnavailable) as exc:
        fx.rate_for(BASE, QUOTE, FRIDAY)
    assert exc.value.reason is reason
    assert exc.value.http_status == status


@pytest.mark.parametrize("raw,why", [
    (b"not json at all", "body is not JSON"),
    (b'[1, 2, 3]', "body is not an object"),
    (b'{"rates":{"NZD":1.08}}', "no publication date"),
    (b'{"date":"not-a-date","rates":{"NZD":1.08}}', "unparseable date"),
    (b'{"date":"2031-03-07"}', "no rates object"),
    (b'{"date":"2031-03-07","rates":{"SEK":1.08}}', "the pair is absent"),
    (b'{"date":"2031-03-07","rates":{"NZD":"abc"}}', "rate is not numeric"),
    (b'{"date":"2031-03-07","rates":{"NZD":0}}', "rate is zero"),
    (b'{"date":"2031-03-07","rates":{"NZD":-1.5}}', "rate is negative"),
    (b'{"date":"2031-03-07","rates":{"NZD":null}}', "rate is null"),
    (b'{"date":"2031-03-07","rates":{"NZD":true}}', "rate is a boolean"),
])
def test_an_unusable_response_is_never_substituted_for(opener, raw, why):
    """R6.6. No default rate and no last-known fallback: each unusable shape defers instead,
    and nothing is written to the cache."""
    opener.result = raw
    with pytest.raises(fx.RateUnavailable):
        fx.rate_for(BASE, QUOTE, FRIDAY)
    assert not q("SELECT 1 FROM fx_rates WHERE base=%s AND quote=%s AND rate_date=%s",
                 (BASE, QUOTE, FRIDAY)), why


def test_a_weekend_request_records_the_returned_date(opener):
    """R6.6. The Saturday is what was asked for; the Friday is what was published. Storing the
    Saturday would have the cache claim a rate the ECB never published that day, and a later
    reconciliation would disagree for a reason nobody could reconstruct."""
    opener.result = _body(FRIDAY.isoformat())
    record = fx.rate_for(BASE, QUOTE, SATURDAY)

    assert record.rate_date == FRIDAY
    assert record.observed_at == datetime(2031, 3, 7, tzinfo=timezone.utc)
    assert record.rate == Decimal("1.0825")
    assert record.source == "fx.example/ecb"

    # Keyed on the published day, so there is no row under the requested one.
    assert q("SELECT 1 FROM fx_rates WHERE base=%s AND quote=%s AND rate_date=%s",
             (BASE, QUOTE, FRIDAY))
    assert not q("SELECT 1 FROM fx_rates WHERE base=%s AND quote=%s AND rate_date=%s",
                 (BASE, QUOTE, SATURDAY))


def test_a_cached_pair_issues_no_http_call(opener):
    """R6.6, R22.4. Seeding the cache is sufficient, which is what lets the multi-currency
    commission tests run with no network. Asserted by counting calls, not by the value."""
    fx.rate_for(BASE, QUOTE, FRIDAY)
    assert opener.calls == 1
    again = fx.rate_for(BASE, QUOTE, FRIDAY)
    assert opener.calls == 1
    assert again.rate == Decimal("1.0825")


def test_two_weekend_days_collapse_onto_the_published_row(opener):
    """The collapse happens on write, not on read. A Sunday request misses the cache -- the key
    is the requested day, exactly -- fetches, and the insert conflicts onto the Friday row that
    is already there, so every commission for that pair and day uses one number."""
    saturday = fx.rate_for(BASE, QUOTE, SATURDAY)
    sunday = fx.rate_for(BASE, QUOTE, SUNDAY)
    assert opener.calls == 2
    assert saturday == sunday
    assert q("SELECT count(*) AS n FROM fx_rates WHERE base=%s AND quote=%s"
             " AND rate_date = ANY(%s)", (BASE, QUOTE, list(ALL_DAYS)))[0]["n"] == 1


@pytest.mark.parametrize("rate", [Decimal("0"), Decimal("-1.5")])
def test_the_table_refuses_a_non_positive_rate(opener, rate):
    """The database is the last line of defence, so it is tested without the module guard in
    front of it. `_store` is called directly: a zero rate produces a zero commission and a
    negative one inverts the sign, and both arrive downstream looking like arithmetic."""
    with pytest.raises(fx.RateUnavailable):
        fx._store(BASE, QUOTE, FRIDAY, rate, "fx.example/ecb")
    assert not q("SELECT 1 FROM fx_rates WHERE base=%s AND quote=%s AND rate_date=%s",
                 (BASE, QUOTE, FRIDAY))


def test_a_rate_too_small_for_the_column_is_refused_by_the_table(opener):
    """The case the module guard cannot catch. NUMERIC(20,10) has ten decimal places, so a rate
    of 1e-11 is positive here and rounds to zero on insert -- caught by fx_rates_rate_check and
    turned into RateUnavailable rather than a 500 on the ingest path."""
    tiny = Decimal("0.00000000001")
    assert tiny > 0
    with pytest.raises(fx.RateUnavailable):
        fx._store(BASE, QUOTE, FRIDAY, tiny, "fx.example/ecb")


def test_a_direct_insert_of_zero_is_refused(opener):
    """The constraint itself, with no Python in the way at all."""
    with pytest.raises(psycopg.Error):
        q("INSERT INTO fx_rates (base, quote, rate_date, rate, source, observed_at)"
          " VALUES (%s,%s,%s,%s,%s,%s)",
          (BASE, QUOTE, FRIDAY, Decimal("0"), "fx.example/ecb",
           datetime(2031, 3, 7, tzinfo=timezone.utc)))


@pytest.mark.parametrize("failure", [
    urllib.error.URLError(OSError(111, "Connection refused")),
    TimeoutError("timed out"),
])
def test_no_failure_text_carries_a_credential_an_origin_or_a_body(opener, failure):
    """R8.2, R8.3. RateUnavailable takes a safe.Reason and not a message, so there is no
    parameter through which any of these could reach deferred_commissions.last_error."""
    opener.result = failure
    with pytest.raises(fx.RateUnavailable) as exc:
        fx.rate_for(BASE, QUOTE, FRIDAY)
    text = str(exc.value)
    assert API_KEY not in text
    assert "fx.example" not in text
    assert BODY_MARKER not in text
    assert "Connection refused" not in text


def test_a_currency_against_itself_is_not_a_rate(opener):
    """Answering with 1 would write a row attributed to a provider that published nothing. A
    commission whose currencies match stores NULL FX columns instead."""
    with pytest.raises(ValueError):
        fx.rate_for(BASE, BASE, FRIDAY)
    assert opener.calls == 0


def test_a_timestamp_is_refused_in_place_of_a_date(opener):
    """Which calendar day an instant falls on depends on the zone it carries, and that choice
    belongs to the caller holding the payment timestamp."""
    with pytest.raises(TypeError):
        fx.rate_for(BASE, QUOTE, datetime(2031, 3, 7, tzinfo=timezone.utc))
    assert opener.calls == 0


def test_the_credential_is_sent_as_a_bearer_token_only_when_set(opener, monkeypatch):
    """Frankfurter needs none, so the header appears only when FX_RATE_API_KEY holds a value."""
    fx.rate_for(BASE, QUOTE, FRIDAY)
    assert opener.headers.get("Authorization") == "Bearer " + API_KEY

    q("DELETE FROM fx_rates WHERE base=%s AND quote=%s AND rate_date=%s", (BASE, QUOTE, FRIDAY))
    monkeypatch.delenv("FX_RATE_API_KEY")
    fx.rate_for(BASE, QUOTE, FRIDAY)
    assert "Authorization" not in opener.headers


@pytest.mark.parametrize("bad", ["https://user:pass@fx.example", "https://fx.example/path",
                                 "https://fx.example?q=1", "file:///tmp/x", "//fx.example"])
def test_an_unusable_origin_defers_and_names_the_variable(opener, monkeypatch, bad):
    """A configured value carrying its own path, query or credential could move the request
    somewhere this module did not intend, so it is refused rather than normalised."""
    monkeypatch.setenv("FX_RATE_BASE_URL", bad)
    with pytest.raises(fx.RateUnavailable) as exc:
        fx.rate_for(BASE, QUOTE, FRIDAY)
    assert exc.value.reason is safe.Reason.CONFIGURATION_ERROR
    assert "FX_RATE_BASE_URL" in str(exc.value)
    assert opener.calls == 0

def test_an_empty_origin_falls_back_to_the_keyless_default(opener, monkeypatch):
    """An unset variable is not a misconfiguration: Frankfurter is the keyless default,
    so moving to another provider that speaks the same shape stays configuration."""
    monkeypatch.setenv("FX_RATE_BASE_URL", "")
    record = fx.rate_for(BASE, QUOTE, FRIDAY)
    assert opener.calls == 1
    assert record.source == "api.frankfurter.dev/ecb"
    assert fx.DEFAULT_BASE_URL == "https://api.frankfurter.dev"
