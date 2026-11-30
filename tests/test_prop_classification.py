"""Property 11: classification and rate follow the registry, never an email match (task 9.3).

Feature: saas-data-integration
Property 11: Classification and rate follow the registry, never an email match
Validates: Requirements 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 9.1, 9.2, 9.4

For any `link_registry` state containing proposed, confirmed and rejected rows, and any affiliate
configuration: a referrer is a Creator_Referrer **if and only if** a confirmed row exists for that
account; the applied rate is `rate_override` when present, else the `AFF_TIERS` rate for the
active paid count, else `REF_USER_RATE_PCT`; and an email match between `affiliates.email` and an
account changes none of it.

THE BICONDITIONAL IS THE POINT. Both directions are generated, because each fails to a different
mistake. "A confirmed row implies Creator_Referrer" passes against a classifier that *also* said
yes to a proposal; "no confirmed row implies User_Referrer" passes against one that ignored the
registry and always said no. The generator draws absent, proposed, confirmed and rejected states
so every example exercises both halves at once.

`REF_USER_RATE_PCT` is set to 11 throughout, and that is load bearing rather than arbitrary. The
default `AFF_TIERS` rate for an affiliate with no paying users is 20, and the default user share
is also 20 -- so with both at their defaults a test cannot tell "the creator tier was applied"
from "the user share was applied", and a classifier that returned the wrong one would pass.

ONE CLAIM OF PROPERTY 11 CANNOT BE ASSERTED END TO END, AND IT IS RECORDED RATHER THAN SKIPPED.
"A commission for an unmatched referrer is marked provisional" describes behaviour
`affiliates.on_payment` deliberately does not have: a comment there marks it a SEAM for tasks 9.1
and 13, because a User_Referrer commission needs the lightweight `kind = 'user_referrer'`
affiliates row that `commissions.affiliate_id` requires, and that row does not exist yet. Until
it does, that path pays the referral perk and no commission. What *is* implemented -- that a
provisional commission is recomputed and cleared on confirmation -- is asserted in
`test_prop_adjustments.py`, and the gap is asserted here as a gap so it cannot be mistaken for
coverage.

Needs a database.
"""
import os
import secrets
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

_RUN = secrets.token_hex(4)
_seq = {"n": 0}

#: The four registry states a referrer's account can be in. `absent` means no row at all, which
#: is the ordinary case for a referrer nobody has matched yet.
STATES = ("absent", "proposed", "confirmed", "rejected")

#: The flat user share, chosen to differ from every tier rate. See the module docstring.
USER_RATE = "11"

#: `AFF_TIERS` at its default, restated rather than imported. The rate for an affiliate with no
#: active paying users is the lowest band, and every affiliate these examples create is new.
EXPECTED_TIER_RATE_AT_ZERO = Decimal("20")


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


@pytest.fixture(autouse=True)
def rates(monkeypatch):
    monkeypatch.setenv("REF_USER_RATE_PCT", USER_RATE)
    monkeypatch.setenv("AFF_TIERS", "0:20,10:30,25:40")
    yield


def _tag(label):
    _seq["n"] += 1
    return label + _RUN + str(_seq["n"])


def _affiliate(rate_override=None, email=None):
    tag = _tag("cls")
    return one("INSERT INTO affiliates (name,email,code,status,rate_override)"
               " VALUES (%s,%s,%s,'active',%s) RETURNING id",
               ("C " + tag, email or (tag + "@x.test"), tag, rate_override))["id"]


def _account():
    return "acct_" + _tag("a")


def _place(affiliate_id, account_id, state):
    """Put one (affiliate, account) pair into `state`.

    `confirm_link` is used for the confirmed case rather than a direct INSERT, because that is
    the only path that also writes `classification_history` and recomputes provisionals -- and a
    property about classification should see the state the application actually produces.
    """
    if state == "absent":
        return
    if state == "proposed":
        linking.propose_link(affiliate_id, account_id)
    elif state == "rejected":
        q("INSERT INTO link_registry (affiliate_id, account_id, state)"
          " VALUES (%s,%s,'rejected')", (affiliate_id, account_id))
    elif state == "confirmed":
        linking.confirm_link(affiliate_id, account_id)


@st.composite
def worlds(draw):
    """Several referrers at once, each in its own registry state, with varied affiliates.

    One example holds a mixture on purpose: the unique partial indexes mean at most one confirmed
    link per affiliate and per account, so each pair gets its own affiliate and its own account
    and the mixture cannot collide.
    """
    size = draw(st.integers(min_value=1, max_value=4))
    return [
        {
            "state": draw(st.sampled_from(STATES)),
            "override": draw(st.one_of(st.none(),
                                       st.sampled_from(["25.00", "32.50", "40.00"]))),
            "email_match": draw(st.booleans()),
        }
        for _ in range(size)
    ]


@settings(max_examples=50, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(world=worlds())
def test_classification_and_rate_follow_the_registry_alone(world):
    for spec in world:
        account = _account()
        # An email match means the affiliates row carries the same address the SaaS account does.
        # R9.2 says that classifies nobody, so it is generated and asserted to change nothing.
        shared_email = (account + "@x.test") if spec["email_match"] else None
        override = None if spec["override"] is None else Decimal(spec["override"])
        affiliate = _affiliate(rate_override=override, email=shared_email)
        _place(affiliate, account, spec["state"])

        confirmed = one("""SELECT 1 AS x FROM link_registry
                           WHERE account_id = %s AND state = 'confirmed'""", (account,))
        classification = linking.classify(account)
        rate, kind = linking.rate_for(account)

        # The biconditional (R8.2, R8.3, R9.1).
        if spec["state"] == "confirmed":
            assert confirmed is not None, spec
            assert classification == "creator_referrer", spec
        else:
            assert confirmed is None, spec
            assert classification == "user_referrer", spec
        assert kind == classification, "rate_for and classify must not disagree"

        # The rate (R8.4, R8.5, R8.6).
        if classification == "creator_referrer":
            expected = override if override is not None else EXPECTED_TIER_RATE_AT_ZERO
        else:
            expected = Decimal(USER_RATE)
        assert rate == expected, (spec, rate, expected)


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(matches=st.integers(min_value=1, max_value=4),
       override=st.one_of(st.none(), st.sampled_from(["30.00", "40.00"])))
def test_an_email_match_changes_nothing(matches, override):
    """R9.2, stated as the negative it is: a proposal is evidence of nothing.

    An email match is exactly what `propose_link` records, so this plants one -- repeatedly, since
    a bridge can propose the same pair many times -- and asserts the classification and the rate
    are identical before and after.
    """
    account = _account()
    affiliate = _affiliate(rate_override=None if override is None else Decimal(override),
                           email=account + "@x.test")

    before = (linking.classify(account), linking.rate_for(account))
    for _ in range(matches):
        linking.propose_link(affiliate, account)
    after = (linking.classify(account), linking.rate_for(account))

    assert before == after == ("user_referrer", (Decimal(USER_RATE), "user_referrer"))
    # Repeated proposals leave one row, so the queue does not grow a duplicate either.
    assert one("""SELECT count(*) AS n FROM link_registry
                  WHERE affiliate_id = %s AND account_id = %s""",
               (affiliate, account))["n"] == 1

    # And confirming is what moves it -- so the test above is not passing because nothing works.
    linking.confirm_link(affiliate, account)
    rate, kind = linking.rate_for(account)
    assert kind == "creator_referrer"
    assert rate == (Decimal(override) if override else EXPECTED_TIER_RATE_AT_ZERO)


@settings(max_examples=30, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(paid=st.integers(min_value=0, max_value=40))
def test_without_an_override_the_tier_table_decides(paid):
    """R8.5. The band is read from the tier table, not from the affiliate row.

    `tier_rate` is called to compute the expectation here, which the other properties avoid --
    and the reason it is acceptable is that the claim being tested is "`rate_for` consults the
    tier table for the active paid count", not "the tier table is correct". The tier table's own
    arithmetic is `test_growth.py`'s subject.
    """
    account, affiliate = _account(), _affiliate(rate_override=None)
    linking.confirm_link(affiliate, account)
    rate, kind = linking.rate_for(account)

    observed_paid = one("SELECT active_paid_users AS n FROM affiliate_stats WHERE id = %s",
                        (affiliate,))["n"]
    assert kind == "creator_referrer"
    assert rate == affiliates.tier_rate(observed_paid)
    # A fresh affiliate has no paying users, so the lowest band applies and the assertion above
    # is pinned to a known value rather than only to agreement.
    assert observed_paid == 0
    assert rate == EXPECTED_TIER_RATE_AT_ZERO


def test_a_signed_override_beats_the_tier_table(rates):
    """R8.4, R8.5, deterministically -- and that is the point of it existing beside the property.

    Mutation testing showed why: ignoring `rate_override` and always using the tier survived one
    run of the property and was caught on the next, with nothing changed between them. The
    generated world has to draw a referrer that is *both* confirmed and carrying an override
    before the override branch is reached at all, and a run that happens not to draw that
    combination cannot catch a mutation inside it. A property that only sometimes reaches the
    code under test is not a weaker test, it is an unreliable one, so the case is pinned here too.
    """
    account, affiliate = _account(), _affiliate(rate_override=Decimal("33.00"))
    linking.confirm_link(affiliate, account)

    rate, kind = linking.rate_for(account)

    assert (rate, kind) == (Decimal("33.00"), "creator_referrer")
    assert rate != EXPECTED_TIER_RATE_AT_ZERO, "the override must not equal the tier it beats"
    assert rate != Decimal(USER_RATE)


def test_the_user_share_and_the_lowest_tier_are_configured_to_differ():
    """Guard for the whole file. If these two were equal, every rate assertion above would pass
    whichever branch the code took, and the property would be asserting nothing."""
    assert Decimal(USER_RATE) != EXPECTED_TIER_RATE_AT_ZERO
    assert affiliates.tier_rate(0) == EXPECTED_TIER_RATE_AT_ZERO


def test_the_provisional_commission_path_is_an_unimplemented_seam():
    """Property 11's remaining clause, recorded as the gap it is.

    "A commission for an unmatched referrer is marked provisional" is not implemented:
    `affiliates.on_payment` marks it a SEAM for tasks 9.1 and 13, because the commission needs a
    lightweight `kind = 'user_referrer'` affiliates row that does not exist yet, and until then
    that path pays the referral perk and no commission.

    Asserted against the source so the gap cannot be mistaken for coverage, and so the day the
    seam is closed this test fails and says which property can then be completed.
    """
    import pathlib
    source = pathlib.Path(affiliates.__file__).read_text(encoding="utf-8")
    assert "SEAM (tasks 9.1, 13)" in source
    # Matched as fragments, because the sentence is wrapped across two comment lines and a
    # contiguous match would be asserting the line width rather than the statement.
    assert "this path pays the perk and" in source
    assert "no commission, exactly as it did before this feature" in source
    # And no code path in affiliates.py writes the provisional column.
    collapsed = source.lower().replace(" ", "")
    assert "provisional=true" not in collapsed
    assert "provisional=%s" not in collapsed
