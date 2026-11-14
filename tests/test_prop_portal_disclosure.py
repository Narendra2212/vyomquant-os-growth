"""Property 21: the portal discloses no forbidden figure, no full address and no session.

Feature: saas-data-integration
Property 21: The portal discloses no forbidden figure, no full address and no session
Validates: Requirements 14.7, 17.5, 18.2

Three disclosures checked against one rendered page, because they fail independently and a page
can be right about one while wrong about another.

The forbidden-figure check runs the compliance block patterns over the markup rather than a
second list written here. Those patterns are what the rest of the system refuses content on, so
a claim the portal may not make is by definition one of them, and a private copy would drift
from the authority the moment either side changed.

The address check reads the planted addresses back out of the database rather than taking them
from the generated Creator, because `plant` makes each address unique per example and the stored
value is the one the page had an opportunity to render. Both halves are asserted: the full
address is absent, and the masked form is present. Absence alone would pass on a page that
rendered no referred account at all.

The session check counts `sessions` rows across the request rather than only looking for a
Set-Cookie header. R18.2 forbids *creating* a session, and a row written without any cookie
coming back would still be a session the creator caused.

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

from growth_api.app import auth, compliance, main, migrate, tokens  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.mask import mask_email  # noqa: E402

from creator_planting import plant  # noqa: E402
from saas_strategies import creator  # noqa: E402


@pytest.fixture(scope="module")
def client():
    migrate.run()
    return TestClient(main.app)


@settings(max_examples=20, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(subject=creator(index=0))
def test_the_portal_discloses_no_figure_no_address_and_no_session(client, subject):
    """Property 21."""
    token = plant(subject)
    affiliate = tokens.resolve(token)["id"]
    stored = [r["user_email"] for r in q("SELECT DISTINCT user_email FROM commissions"
                                         " WHERE affiliate_id=%s", (affiliate,))]
    assert stored, "nothing was planted, so the page has nothing it could disclose"

    before = one("SELECT count(*) AS n FROM sessions")["n"]
    answer = client.get("/p/" + token)
    after = one("SELECT count(*) AS n FROM sessions")["n"]
    assert answer.status_code == 200, answer.status_code
    markup = answer.text

    # R18.2: no Growth_OS session for a creator, by row count as well as by cookie.
    assert after == before, "the portal created a session row"
    assert auth.SESSION_COOKIE not in answer.cookies, "the portal set a session cookie"
    assert "set-cookie" not in {k.lower() for k in answer.headers}, dict(answer.headers)

    # R17.5: the masked form, and never the address it was made from.
    for address in stored:
        assert address not in markup, ("a full referred address is rendered", address)
        assert mask_email(address) in markup, ("the masked address is missing", address)
        local = address.rpartition("@")[0]
        if len(local) > 1:
            assert local[1:] not in markup, ("more of a local part than its first character",
                                             local)

    # R14.7: no claim the rest of the system would refuse to publish.
    assert compliance.check(markup, "portal").blocking == [], (
        compliance.check(markup, "portal").blocking)
