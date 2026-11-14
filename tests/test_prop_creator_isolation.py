"""Property 14: a creator page renders that creator and nothing belonging to any other.

Feature: saas-data-integration
Property 14: Creator row isolation
Validates: Requirements 15.4, 22.5

Two or three creators are planted from `affiliate_world()`, the portal is rendered for each of
them in turn, and the markup is searched for every value belonging to the others. The
disjointness the strategy guarantees is what makes that search mean anything: if two creators
could draw the same referred domain or the same commission amount, a leaked row would be
indistinguishable from the data of the creator being rendered, and this test would pass while
the defect shipped.

The false-negative guard is the other half, and it is not optional. A page that rendered nothing
at all contains no value from another creator either, so "no foreign value present" is satisfied
by the empty string, by a 404, and by a handler that returns early on any error. Every example
therefore also asserts that the page names its own creator, shows its own referred domain, and
carries at least one of its own amounts. A property that passes on an empty page is not a
property.

Every creator in the world is rendered rather than only the first, because a handler leaking rows
under one affiliate ordering and not another would pass a test that rendered a single page.

The planted commissions carry their minor-unit columns explicitly. An insert naming only the
NUMERIC columns leaves amount_minor NULL, the view returns NULL, and the portal renders a dash --
which would satisfy the isolation half of this property while rendering none of the data the
guard looks for.

Needs a database.
"""
import os
import secrets
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import main, migrate, tokens  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

from saas_strategies import _BASE_MULTIPLE, _RATE_PCT, affiliate_world  # noqa: E402

#: Unique per run rather than per process: a counter alone would collide with the rows an
#: earlier run of this file left behind, so the test would pass only against a fresh database.
_RUN = secrets.token_hex(4)

#: A generated row has to be internally truthful as well as distinguishable, because the page
#: shows base, rate and earned side by side. The rate is the inverse of the base multiple, and
#: that is asserted rather than assumed so a later edit to either one in the strategy cannot
#: quietly start planting rows whose arithmetic does not hold.
assert Decimal(_RATE_PCT) * _BASE_MULTIPLE == 100


def _rupees(minor: int) -> str:
    """The NUMERIC value a minor-unit column mirrors.

    `commissions_currency_mirror` and `commissions_base_mirror` both require
    `*_inr = *_minor / 100` while the currency is INR, so the two representations have to be
    written together or the insert is refused.
    """
    return str(Decimal(minor) / 100)


@pytest.fixture(scope="module")
def client():
    """Module-scoped: Hypothesis re-enters the test body once per example, and rebuilding the
    application per example would dominate the runtime without testing anything."""
    migrate.run()
    return TestClient(main.app)


def _plant(creator) -> str:
    """Insert one generated creator with its referrals, and return its portal token.

    A per-call suffix is appended to the code and to the affiliate address, because `affiliates`
    holds unique constraints on both and Hypothesis draws the same label across examples. It is
    appended rather than prepended so the generated code stays a substring of the stored one,
    which is what keeps it usable as a fingerprint.

    The referred addresses take that suffix inside the local part and never in the domain. The
    domain is the fingerprint, because `mask_email` is what the page renders and it keeps the
    domain while destroying the local part. A suffix in the domain would make every fingerprint
    unique per example, and the isolation assertion would then hold vacuously.

    Status `payable` rather than `pending`, so each row reaches the summary card as well as the
    commissions table and the guard has a total to find.
    """
    tag = _RUN + secrets.token_hex(3)
    code = creator.code + "-" + tag
    aff = one("INSERT INTO affiliates (name,email,code,status,kind)"
              " VALUES (%s,%s,%s,'active','creator') RETURNING id",
              (creator.name, "p14-" + tag + "@x.test", code))["id"]
    for serial, r in enumerate(creator.referrals):
        local, _, domain = r.email.rpartition("@")
        email = local + "-" + tag + "@" + domain
        payment = "p14_" + tag + "_" + str(serial)
        q("INSERT INTO payments (payment_id,user_email,amount_inr,plan,amount_minor,currency)"
          " VALUES (%s,%s,%s,%s,%s,'INR')",
          (payment, email, _rupees(r.base_minor), r.plan, r.base_minor))
        q("INSERT INTO attributions (user_email,kind,affiliate_id,code,status,source)"
          " VALUES (%s,'affiliate',%s,%s,'valid','click')", (email, aff, code))
        q("INSERT INTO commissions (affiliate_id,payment_id,user_email,base_inr,rate_pct,"
          "amount_inr,status,base_minor,amount_minor,amount_currency,src_base_minor,"
          "src_amount_minor,src_currency)"
          " VALUES (%s,%s,%s,%s,%s,%s,'payable',%s,%s,'INR',%s,%s,'INR')",
          (aff, payment, email, _rupees(r.base_minor), _RATE_PCT, _rupees(r.amount_minor),
           r.base_minor, r.amount_minor, r.base_minor, r.amount_minor))
    return tokens.issue(aff)


@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(world=affiliate_world())
def test_a_creator_page_carries_no_value_belonging_to_another_creator(client, world):
    """Property 14."""
    planted = [(c, _plant(c)) for c in world.creators]
    for subject, token in planted:
        answer = client.get("/p/" + token)
        assert answer.status_code == 200, answer.status_code
        markup = answer.text

        # The false-negative guard, asserted before the property it protects: without it every
        # assertion below would also hold for an empty page.
        assert subject.name in markup, "the page does not name its own creator"
        assert subject.domain in markup, "the page shows none of its own referred accounts"
        own_money = [v for v in subject.fingerprints() if v.startswith("\u20b9")]
        assert any(v in markup for v in own_money), (
            "the page rendered none of its own amounts", own_money[:4])

        # The property itself.
        for other, _unused in planted:
            if other.index == subject.index:
                continue
            for value in other.fingerprints():
                assert value not in markup, (
                    "a value of creator " + str(other.index)
                    + " is rendered on the page of creator " + str(subject.index), value)
