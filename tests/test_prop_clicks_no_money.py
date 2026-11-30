"""Property 19: clicks cannot move money (task 7.7).

Feature: saas-data-integration
Property 19: Clicks cannot move money
Validates: Requirements 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 13.7

Three claims:

1. For any click set, including the empty one, and any value of `AFF_COOKIE_DAYS`, the commission
   created for a given relationship and payment is *identical*.
2. A signup carrying a code with no corresponding relationship produces no commission-bearing
   attribution.
3. No attribution ever carries the retired `no matching click within window` flag reason, while
   the self-referral and disposable-domain reasons still fire.

WHY THIS PROPERTY IS WORTH GENERATING RATHER THAN ASSERTING ONCE. The retired flag reason set
`status = 'flagged'`, and `on_payment` refuses to pay on a flagged row -- so before R13.2 a
creator whose referral typed the code by hand instead of clicking the link had a real commission
silently blocked by the absence of a click. The failure was invisible: the money simply never
appeared. Varying the click set *and* the cookie window across a fixed relationship is what shows
the dependency is gone rather than merely renamed.

`AFF_COOKIE_DAYS` IS PATCHED ON THE MODULE, NOT IN THE ENVIRONMENT. `affiliates.COOKIE_DAYS` is
read once at import, so `monkeypatch.setenv` would change nothing and every example would run at
the default 60 -- a property that silently tested one value while claiming to test any. It is set
to extremes including zero and a negative window, because zero is the value that makes *every*
click stale and is therefore the one most likely to reintroduce a gate.

Needs a database.
"""
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import affiliates, linking, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.money import Money  # noqa: E402

_RUN = secrets.token_hex(4)
_seq = {"n": 0}

#: The reason R13.6 retires. Asserted absent from every attribution this file creates *and* from
#: the source, because a string can come back.
RETIRED_REASON = "no matching click within window"

#: Columns that decide what a creator is paid. Two commissions are "identical" when these match;
#: `id`, `created_at` and `payment_id` necessarily differ between runs.
MONEY_COLUMNS = ("affiliate_id", "rate_pct", "amount_minor", "amount_currency",
                 "base_minor", "status", "provisional", "adjustment_reason")


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


def _tag(label):
    _seq["n"] += 1
    return label + _RUN + str(_seq["n"])


def _affiliate():
    tag = _tag("clk")
    return one("INSERT INTO affiliates (name,email,code,status)"
               " VALUES (%s,%s,%s,'active') RETURNING id",
               ("K " + tag, tag + "@x.test", tag))["id"]


def _code_of(affiliate_id):
    return one("SELECT code FROM affiliates WHERE id=%s", (affiliate_id,))["code"]


def _click(code, utm=None, age_days=0):
    click_id = _tag("cid")
    q("""INSERT INTO clicks (id, kind, code, utm_content, created_at)
         VALUES (%s,'affiliate',%s,%s,%s)""",
      (click_id, code, utm, datetime.now(timezone.utc) - timedelta(days=age_days)))
    return click_id


def _relationship(email, account_id, code):
    """A commission-bearing attribution, which is the only kind that pays (R13.1, R13.2)."""
    return linking.record_relationship({
        "email": email,
        "props": {
            "referrer_account_id": account_id,
            "referred_account_id": "referred_" + _tag("r"),
            "relationship_created_at": "2034-01-01T00:00:00Z",
            "ref_code": code,
        },
    })


def _pay(email, minor=100000, currency="INR"):
    """One payment through `on_payment`, which inserts the `payments` row itself.

    The first draft inserted it here first, and that silently disabled the whole file:
    `on_payment` opens with `INSERT ... ON CONFLICT DO NOTHING RETURNING payment_id` and returns
    `None` when nothing came back, because a redelivery must change nothing (R3.2, R3.3). A
    pre-inserted row makes every call look like a redelivery, so no commission and no deferral
    was ever created and the assertions failed for a reason that had nothing to do with clicks.
    """
    payment_id = _tag("pay")
    return affiliates.on_payment(email, payment_id, Money(minor, currency), "pro",
                                 datetime.now(timezone.utc)), payment_id


def _commission_shape(payment_id):
    row = one("SELECT * FROM commissions WHERE payment_id=%s AND status<>'adjustment'",
              (payment_id,))
    return None if row is None else {c: row[c] for c in MONEY_COLUMNS}


#: Click sets, including the empty one. Each entry is (utm_content, age_in_days).
_CLICK_SETS = st.lists(
    st.tuples(st.one_of(st.none(), st.sampled_from(["video-a", "video-b"])),
              st.integers(min_value=0, max_value=400)),
    min_size=0, max_size=4)

#: Cookie windows including zero and a negative one. Zero makes every click stale, which is the
#: value most likely to reintroduce a gate if one came back.
_WINDOWS = st.sampled_from([0, 1, 7, 60, 365, -1])


@settings(max_examples=50, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(clicks=_CLICK_SETS, window=_WINDOWS, minor=st.integers(min_value=100, max_value=900000))
def test_the_commission_is_identical_whatever_the_clicks_and_the_window(clicks, window, minor,
                                                                       monkeypatch):
    """Claim 1. R13.1, R13.2, R13.5.

    Two payments for two accounts referred by one confirmed creator: one account with the
    generated click set and cookie window, one with neither. The commissions must match on every
    column that decides what is paid.
    """
    monkeypatch.setattr(affiliates, "COOKIE_DAYS", window)
    affiliate = _affiliate()
    account = "acct_" + _tag("a")
    linking.confirm_link(affiliate, account)
    code = _code_of(affiliate)

    # The account that clicked, possibly many times and possibly long ago.
    clicked_email = _tag("c") + "@x.test"
    for utm, age in clicks:
        click_id = _click(code, utm=utm, age_days=age)
        affiliates.attribute_signup(clicked_email, {"ref_code": code, "click_id": click_id})
    _relationship(clicked_email, account, code)
    clicked_result, clicked_payment = _pay(clicked_email, minor=minor)

    # The account that never clicked anything at all.
    quiet_email = _tag("q") + "@x.test"
    _relationship(quiet_email, account, code)
    quiet_result, quiet_payment = _pay(quiet_email, minor=minor)

    clicked_shape = _commission_shape(clicked_payment)
    quiet_shape = _commission_shape(quiet_payment)

    assert clicked_shape is not None, clicked_result
    assert quiet_shape is not None, quiet_result
    assert clicked_shape == quiet_shape, (clicks, window, clicked_shape, quiet_shape)


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(clicks=_CLICK_SETS, window=_WINDOWS)
def test_a_code_with_no_relationship_bears_no_commission(clicks, window, monkeypatch):
    """Claim 2. R13.7: the signup is recorded and nothing becomes payable."""
    monkeypatch.setattr(affiliates, "COOKIE_DAYS", window)
    affiliate = _affiliate()
    code = _code_of(affiliate)
    email = _tag("n") + "@x.test"

    for utm, age in clicks:
        click_id = _click(code, utm=utm, age_days=age)
        affiliates.attribute_signup(email, {"ref_code": code, "click_id": click_id})
    affiliates.attribute_signup(email, {"ref_code": code})

    attribution = one("SELECT * FROM attributions WHERE user_email=%s", (email,))
    # The signup *is* recorded -- R13.7 says record it, not discard it.
    assert attribution is not None
    # ...and it is click-sourced, which is what makes it bear no commission.
    assert attribution["source"] == "click", attribution
    assert attribution["relationship_created_at"] is None

    _result, payment_id = _pay(email)
    assert _commission_shape(payment_id) is None, "a click-sourced row paid a commission"
    # The payment is on the books and the commission waits for a relationship (R3.5).
    assert one("SELECT 1 AS x FROM deferred_commissions WHERE payment_id=%s",
               (payment_id,)) is not None


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(clicks=_CLICK_SETS, window=_WINDOWS)
def test_the_retired_flag_reason_never_appears(clicks, window, monkeypatch):
    """Claim 3, first half. R13.6."""
    monkeypatch.setattr(affiliates, "COOKIE_DAYS", window)
    affiliate = _affiliate()
    code = _code_of(affiliate)
    email = _tag("f") + "@x.test"

    # A signup with no click at all is the case the retired reason used to flag.
    affiliates.attribute_signup(email, {"ref_code": code})
    for utm, age in clicks:
        affiliates.attribute_signup(email, {"ref_code": code,
                                            "click_id": _click(code, utm=utm, age_days=age)})

    attribution = one("SELECT status, flag_reason FROM attributions WHERE user_email=%s",
                      (email,))
    assert attribution is not None
    assert attribution["flag_reason"] != RETIRED_REASON
    # A clickless signup must be `valid`, not `flagged`: a flagged row is one `on_payment`
    # refuses to pay on, which is the dependency R13.2 removes.
    assert attribution["status"] == "valid", attribution
    assert q("""SELECT count(*) AS n FROM attributions WHERE flag_reason = %s""",
             (RETIRED_REASON,))[0]["n"] == 0


@settings(max_examples=30, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(domain=st.sampled_from(sorted(affiliates.DISPOSABLE)),
       clicks=_CLICK_SETS)
def test_the_disposable_domain_check_still_fires(domain, clicks, monkeypatch):
    """Claim 3, second half. R13.6 retires one reason and keeps two."""
    monkeypatch.setattr(affiliates, "COOKIE_DAYS", 60)
    affiliate = _affiliate()
    code = _code_of(affiliate)
    email = _tag("d") + "@" + domain

    for utm, age in clicks:
        _click(code, utm=utm, age_days=age)
    affiliates.attribute_signup(email, {"ref_code": code})

    attribution = one("SELECT status, flag_reason FROM attributions WHERE user_email=%s",
                      (email,))
    assert attribution["status"] == "flagged"
    assert attribution["flag_reason"] == "disposable email domain"


@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(clicks=_CLICK_SETS)
def test_the_self_referral_check_still_fires(clicks, monkeypatch):
    """Claim 3, third half -- R13.6 keeps this one too."""
    monkeypatch.setattr(affiliates, "COOKIE_DAYS", 60)
    affiliate = _affiliate()
    code = _code_of(affiliate)
    own_email = one("SELECT email FROM affiliates WHERE id=%s", (affiliate,))["email"]

    for utm, age in clicks:
        _click(code, utm=utm, age_days=age)
    affiliates.attribute_signup(own_email, {"ref_code": code})

    attribution = one("SELECT status, flag_reason FROM attributions WHERE user_email=%s",
                      (own_email,))
    assert attribution["status"] == "rejected"
    assert attribution["flag_reason"] == "self-referral"


def test_the_cookie_window_still_governs_analytics_labelling():
    """R13.5, the half that survives: the window decides whether a click's `utm_content` is
    attached, and nothing else. Without this the property above would be satisfied by deleting
    `AFF_COOKIE_DAYS` altogether, which would lose the creator's per-video tagging."""
    import unittest.mock as mock

    affiliate = _affiliate()
    code = _code_of(affiliate)

    fresh_email = _tag("fresh") + "@x.test"
    with mock.patch.object(affiliates, "COOKIE_DAYS", 30):
        affiliates.attribute_signup(
            fresh_email, {"ref_code": code, "click_id": _click(code, utm="video-x", age_days=1)})
    assert one("SELECT utm_content FROM attributions WHERE user_email=%s",
               (fresh_email,))["utm_content"] == "video-x"

    stale_email = _tag("stale") + "@x.test"
    with mock.patch.object(affiliates, "COOKIE_DAYS", 30):
        affiliates.attribute_signup(
            stale_email, {"ref_code": code, "click_id": _click(code, utm="video-y", age_days=90)})
    assert one("SELECT utm_content FROM attributions WHERE user_email=%s",
               (stale_email,))["utm_content"] is None, "a stale click must not label the signup"


def test_the_retired_reason_is_absent_from_the_source():
    """R13.6. A string can come back, so the retirement is asserted against the code as well as
    against the rows."""
    import pathlib

    # The *quoted* forms only. `affiliates.py` names the reason in a docstring explaining why it
    # was retired, which is documentation worth keeping -- the first version of this test flagged
    # that and would have pushed the next reader to delete the explanation rather than the code.
    # What must not exist is the string as a value.
    literals = ('"' + RETIRED_REASON + '"', "'" + RETIRED_REASON + "'")
    for module in (affiliates, linking):
        source = pathlib.Path(module.__file__).read_text(encoding="utf-8")
        occurrences = [line.strip() for line in source.splitlines()
                       if any(literal in line for literal in literals)]
        assert occurrences == [], (module.__name__, occurrences)
