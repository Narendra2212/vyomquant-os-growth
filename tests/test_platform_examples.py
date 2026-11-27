"""Example-based tests: request context, degradation, health and audit rows.

Feature: unified-platform-integration
Validates: Requirements 5.7, 5.8, 5.9, 5.10, 9.1, 9.2, 9.3, 11.8, 12.1, 12.2, 12.3

Feature: saas-data-integration
Validates: Requirements 20.2

These four groups are example-based by design. The testing strategy records them as criteria
that do not vary meaningfully with generated input: the nav cookie either names a real group
or it does not, and /health either answers or it does not. Generating over them would add
runtime and find nothing.

Every outbound call is scripted through the integrations._build_opener seam, so nothing here
touches a network.
"""
import os
import time
import urllib.error

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import integrations as I  # noqa: E402
from growth_api.app import main, nav, readiness, registry  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

class _Unreachable:
    """Scripted transport that refuses every call and counts them."""

    def __init__(self):
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        raise urllib.error.URLError("scripted refusal")


def _anon():
    return TestClient(main.app)


@pytest.fixture(scope="module", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture
def owner(migrated):
    from growth_api.app import auth

    q("TRUNCATE users, sessions, login_attempts, audit_log RESTART IDENTITY CASCADE")
    auth.bootstrap_owner()
    client = _anon()
    signed_in = client.post(
        "/login", data={"login": "admin", "password": "p"}, follow_redirects=False
    )
    assert signed_in.status_code == 303, signed_in.status_code
    return client

@pytest.fixture
def unreachable():
    """Bind the refusing transport for one test and restore the real one afterwards."""
    original = I._build_opener
    stub = _Unreachable()
    I._build_opener = lambda: stub
    readiness.clear()
    try:
        yield stub
    finally:
        I._build_opener = original
        readiness.clear()


def test_health_answers_without_touching_the_network(unreachable):
    """R11.8. The container health check runs on a timer, so it must not probe products: a
    liveness endpoint that depends on nineteen third parties is not a liveness endpoint."""
    answer = _anon().get("/health")
    assert answer.status_code == 200
    assert answer.json() == {"ok": True}
    assert unreachable.calls == 0

def _collapsed_groups(markup):
    """Group names whose disclosure element rendered without the open attribute."""
    closed = []
    for fragment in markup.split("<details class=g ")[1:]:
        head = fragment.split(">", 1)[0]
        name = head.split('data-g="', 1)[1].split('"', 1)[0]
        if " open" not in head:
            closed.append(name)
    return closed


def test_a_cookie_naming_no_real_group_collapses_nothing(owner):
    """R5.7. The cookie is attacker-controlled, so an unrecognised value must be dropped
    rather than hiding part of the sidebar or reaching the markup."""
    owner.cookies.set(nav.COLLAPSE_COOKIE, "NotAGroup.OperationsX.<b>injected</b>")
    page = owner.get("/admin")
    assert page.status_code == 200
    assert _collapsed_groups(page.text) == []
    for token in ("NotAGroup", "OperationsX", "injected"):
        assert token not in page.text, token


def test_a_cookie_naming_a_real_group_collapses_exactly_that_group(owner):
    """R5.7. Guard for the test above: if no cookie value ever collapsed anything, the
    assertion that a bogus one collapses nothing would prove nothing."""
    owner.cookies.set(nav.COLLAPSE_COOKIE, "Operations")
    page = owner.get("/admin")
    assert _collapsed_groups(page.text) == ["Operations"]

def test_an_unauthenticated_get_redirects_and_remembers_where_it_was_going(owner):
    """R5.8. The next parameter is what makes a bookmarked product page usable: sign in once
    and land where you meant to, rather than on the dashboard."""
    answer = _anon().get("/admin/readiness", follow_redirects=False)
    assert answer.status_code == 303
    assert answer.headers["location"] == "/login?next=/admin/readiness"


def test_an_unauthenticated_post_is_refused_rather_than_redirected(owner):
    """R5.9. A redirect would turn a write into a silent no-op that looks like success, so an
    unauthenticated non-GET gets 401 instead."""
    answer = _anon().post("/readiness/refresh", follow_redirects=False)
    assert answer.status_code == 401

def _join_as(owner, role):
    """Invite and accept, returning a client signed in at the requested role."""
    posted = owner.post(
        "/admin/team", data={"name": role.title(), "email": role + "@example.test",
                             "role": role}, follow_redirects=False,
    )
    assert posted.status_code == 303, posted.status_code
    link = posted.headers["location"].split("link=")[1].split("&")[0]
    path = "/invite/" + link.rsplit("/invite/", 1)[1]
    client = _anon()
    joined = client.post(
        path, data={"password": "a-strong-pass-123", "password2": "a-strong-pass-123"},
        follow_redirects=False,
    )
    assert joined.status_code == 303, joined.status_code
    return client


def test_an_under_ranked_session_is_refused_on_both_methods(owner):
    """R5.10. A viewer is signed in and still cannot reach an admin surface, by GET or POST."""
    viewer = _join_as(owner, "viewer")
    assert viewer.get("/admin/readiness").status_code == 403
    assert viewer.post("/readiness/refresh").status_code == 403
    assert viewer.get("/admin/activity").status_code == 403


NATIVE = next(entry for entry in registry.REGISTRY if entry.tier == "native")

#: Pinned (task 16.8). `REGISTRY` is sorted by case-folded label, so this selection is decided by
#: alphabetical accident rather than by anything about the test, and the Error_Bridge added a
#: native entry (`sentry`) that could have changed it. It did not -- Chatwoot still sorts first --
#: but "the first native entry" is only a useful subject while everyone knows which one it is.
#: A registry change that reselects silently now fails here instead of quietly re-pointing every
#: assertion below at a different product.
assert NATIVE.key == "chatwoot", NATIVE.key


def test_an_unreachable_product_renders_the_page_and_names_what_to_check(owner, unreachable):
    """R9.1, R9.2, R9.3. The failure is reported in the page, in plain language, with the
    variable names to inspect and no variable values. It is also reported quickly: a product
    page that hangs is worse than one that says the product is down."""
    started = time.monotonic()
    page = owner.get("/admin/products/" + NATIVE.key)
    elapsed = time.monotonic() - started
    assert page.status_code == 200
    assert elapsed < 12, elapsed
    assert NATIVE.label in page.text
    assert NATIVE.base_env in page.text
    for name in NATIVE.probe_secret_envs:
        assert name in page.text

def test_one_unreachable_product_leaves_every_other_entry_usable(owner, unreachable):
    """R9.3. Isolation is the whole point of the cache split: one product being down must not
    take the sidebar, the dashboard or any other product page with it."""
    assert owner.get("/admin/products/" + NATIVE.key).status_code == 200
    groups, _active = nav.build_nav("owner")
    hrefs = [item.href for group in groups for item in group.items if item.href]
    assert len(hrefs) > 8, hrefs
    for href in hrefs:
        assert owner.get(href, follow_redirects=False).status_code in (200, 303), href

def _kpi(markup, label):
    """The ratio rendered in the integrations KPI card carrying this label."""
    fragment = markup.split('<div class="muted">' + label + '</div><h2>', 1)[1]
    return fragment.split("</h2>", 1)[0]


def _stated_totals(client):
    """The page markup, plus the connector total as each KPI card divides by it."""
    page = client.get("/admin/integrations")
    assert page.status_code == 200
    ratios = [_kpi(page.text, label) for label in ("Configured", "Connected")]
    return page.text, [int(ratio.split("/")[1]) for ratio in ratios]


def test_the_integrations_page_counts_the_connectors_it_actually_has(owner, unreachable, monkeypatch):
    """R20.2. The page used to read "Seven connector slots" and divide both KPIs by a literal
    7, so an eighth connector would have rendered 8/7 with nothing failing. Trimming
    CONNECTORS and re-rendering is what proves the counts are derived rather than typed:
    asserting against today's seven would pass on the hardcoded version too."""
    total = len(I.CONNECTORS)
    markup, denominators = _stated_totals(owner)
    assert denominators == [total, total]
    assert f"{total} connector slot" in markup
    assert "Seven connector" not in markup

    monkeypatch.setattr(I, "CONNECTORS", I.CONNECTORS[:-1])
    markup, denominators = _stated_totals(owner)
    assert denominators == [total - 1, total - 1]
    assert f"{total - 1} connector slot" in markup


def _audit(action):
    return one(
        "SELECT user_id, action, target, detail, at FROM audit_log WHERE action = %s"
        " ORDER BY id DESC LIMIT 1",
        (action,),
    )


def test_signing_in_writes_a_complete_audit_row(owner):
    """R12.1, R12.2. The owner fixture has already signed in, so the row must be there."""
    row = _audit("login")
    assert row is not None
    assert row["user_id"] is not None
    actor = one("SELECT email FROM users WHERE id = %s", (row["user_id"],))
    assert row["target"] == actor["email"]
    assert row["at"] is not None

def test_signing_out_writes_an_audit_row(owner):
    """R12.1. Sign-out is on the list of audited events, so ending a session leaves a trace.
    Without it the log shows every arrival and no departure."""
    assert _audit("logout") is None
    assert owner.post("/logout", follow_redirects=False).status_code == 303
    row = _audit("logout")
    assert row is not None
    assert row["user_id"] is not None
    assert row["at"] is not None

def test_a_role_change_records_both_the_old_and_the_new_role(owner):
    """R12.1, R12.2. The detail string carries the transition, which is the part an owner
    actually needs when asking why somebody could reach a page last week."""
    _join_as(owner, "editor")
    target = one("SELECT id, email FROM users WHERE email = %s", ("editor@example.test",))
    changed = owner.post(
        "/admin/team/" + str(target["id"]),
        data={"action": "role", "role": "admin"}, follow_redirects=False,
    )
    assert changed.status_code == 303, changed.status_code
    row = _audit("role_changed")
    assert row is not None
    assert row["target"] == target["email"]
    assert row["detail"] == "editor -> admin", row["detail"]

def test_the_activity_log_is_served_from_admin_rank_upward(owner):
    """R12.3. The boundary is rank, not an allow-list of roles, so admin and owner both get
    in and editor does not."""
    assert owner.get("/admin/activity").status_code == 200
    assert _join_as(owner, "admin").get("/admin/activity").status_code == 200
    assert _join_as(owner, "editor").get("/admin/activity").status_code == 403