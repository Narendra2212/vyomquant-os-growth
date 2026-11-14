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

import pytest
from hypothesis import HealthCheck, given, settings

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import main, migrate  # noqa: E402

from creator_planting import plant  # noqa: E402
from saas_strategies import affiliate_world  # noqa: E402


@pytest.fixture(scope="module")
def client():
    """Module-scoped: Hypothesis re-enters the test body once per example, and rebuilding the
    application per example would dominate the runtime without testing anything."""
    migrate.run()
    return TestClient(main.app)


@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(world=affiliate_world())
def test_a_creator_page_carries_no_value_belonging_to_another_creator(client, world):
    """Property 14."""
    planted = [(c, plant(c)) for c in world.creators]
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
