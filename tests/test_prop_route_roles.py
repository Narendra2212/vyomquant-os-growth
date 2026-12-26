"""Property 25: every route enforces its recorded minimum role (task 20.1).

Feature: saas-data-integration
Property 25: Every route this feature adds enforces its recorded minimum role
Validates: Requirements 9.9, 12.8, 16.8, 18.4, 18.5, 20.9

Two halves, and they fail in different ways.

**The structural half** reads the live route table and classifies every route by how it is
protected. R18.5 asks the suite to check that every route "either carries a role dependency or
resolves access through Scoped_Accessor", and the only way to check *every* route is to enumerate
them from the application rather than from a list someone maintains. A route added later with no
protection at all lands in no category and fails `test_every_route_is_accounted_for`, which is the
guard that keeps working after this feature is finished.

**The behavioural half** is the property proper: for any admin route and any role below that
route's recorded minimum, the request is refused. The minimum is read out of the closure
`require_role` captured, so the expectation comes from what the route actually declares rather
than from a table in the test that could drift from it.

WHY THE MINIMUM IS INTROSPECTED RATHER THAN LISTED. A list of (path, role) pairs in the test
would be a second copy of the authorisation model, and the failure mode is the dangerous
direction: when someone lowers a route's minimum from admin to editor, a stale list keeps
asserting the old, stricter rule and the test goes on passing while the route has been opened up.
Reading the closure means the test asserts the declared minimum is *enforced*, and a separate
assertion pins which routes may be below admin at all.

Needs a database: every behavioural assertion goes through a signed-in session.
"""
import os
import secrets

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, main, migrate  # noqa: E402
from growth_api.app.auth import ROLE_RANK  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from tests._routes import flat_routes  # noqa: E402

_RUN = secrets.token_hex(4)

#: The Creator_Portal, and the single exception R18.5 names. These resolve a Creator_Token --
#: `/p/{token}` through `ScopedAccessor.for_token`, `/contract/{token}` and
#: `/p/{token}/confirm-link` through `tokens.resolve` -- and deliberately create no session. A
#: role dependency here would be wrong, not missing: a creator is not a Growth_OS user (R18.2).
CREATOR_PREFIXES = ("/p/", "/contract/")

#: Routes that are public by design, each with the reason it cannot carry a role. Enumerated, not
#: pattern-matched: this is the list that decides what is reachable unauthenticated, so adding to
#: it should be a visible edit.
PUBLIC = {
    "/": "the root redirect",
    "/health": "liveness, read by the container and by uptime monitoring",
    "/login": "the sign-in form itself",
    "/logout": "ends a session; requiring one to end one is circular",
    "/join": "invite acceptance, before the user exists",
    "/invite/{token}": "invite acceptance, authenticated by the invite token",
    "/unsubscribe": "a signed link in an email; the signature is the authorisation (R13)",
    "/r/{code}": "the public referral redirect",
    # The link that goes inside a published social post, so its callers are strangers who have
    # no session and never will. It grants nothing: it writes one `social_clicks` row and
    # redirects. The destination is read only from `social_platform_targets.tracked_url`,
    # recorded at compose time, and never from a query parameter -- an open redirect here would
    # let anyone launder a phishing URL behind this domain, which is the one way a public
    # redirect can be dangerous.
    "/s/{target_id}": "the public social click redirect; a stranger following a link in a "
                      "published post has no session (socialui.social_click)",
    # The same mechanism as /unsubscribe, for the same reason: the authorisation is an HMAC
    # inside the URL, verified with `compare_digest` before anything is read, and the consumer
    # is a clipping provider's fetcher rather than a person who could hold a session. The grant
    # names one asset id and carries its own expiry inside the signature, so it is equivalent in
    # power to the S3 presigned URL it stands in for when S3 is not the media backend.
    "/media/grant/{asset_id}": "a signed, expiring, single-asset media grant; the signature is "
                               "the authorisation (creative.media_grant)",
    # Policy pages every platform's app review opens without signing in (legal.py). Static
    # text: they read nothing and write nothing.
    "/legal/privacy": "public privacy policy for platform app reviews (legal.privacy)",
    "/legal/terms": "public terms of service for platform app reviews (legal.terms)",
    "/legal/data-deletion": "public data-deletion instructions (legal.data_deletion)",
    "/public/blog-feed.json": "articles approved for the public website (blog.blog_feed)",
}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


def _deps(route):
    """Every Dependant in a route's tree, outermost first."""
    found = []
    stack = list(getattr(getattr(route, "dependant", None), "dependencies", []) or [])
    while stack:
        dep = stack.pop()
        found.append(dep)
        stack.extend(getattr(dep, "dependencies", []) or [])
    return found


def _min_role(route):
    """The minimum role a route declares, read from the closure `require_role` captured.

    `require_role(min_role)` returns an inner `dep`, so the role is not an attribute of anything
    -- it lives in the closure. Reading it there is what makes the expectation come from the
    route's own declaration instead of from a list in this file.
    """
    for dep in _deps(route):
        call = getattr(dep, "call", None)
        if getattr(call, "__qualname__", "").startswith("require_role."):
            for cell in getattr(call, "__closure__", None) or ():
                value = cell.cell_contents
                if isinstance(value, str) and value in ROLE_RANK:
                    return value
    return None


def _needs_api_key(route):
    for dep in _deps(route):
        if getattr(getattr(dep, "call", None), "__qualname__", "") == "require_key":
            return True
    return False


def _needs_device_token(route):
    """Whether this route authenticates an enrolled OBS workstation rather than a person.

    Checked by finding `require_device` in the dependency tree, not by matching a path prefix:
    a prefix would forgive any future route that happened to live under `/obs/v1/`, and the
    claim being made here is that the route actually resolves a device credential.

    The device is a non-user principal with its own revocable token, like a Creator_Token --
    a role dependency would be wrong rather than missing, because an agent is not a Growth OS
    user. What it *is* bounded by lives in `obsdevice.require_device`: an approved,
    unrevoked device with an unexpired token, and nothing else.
    """
    for dep in _deps(route):
        if getattr(getattr(dep, "call", None), "__qualname__", "") == "require_device":
            return True
    return False


ROUTES = [r for r in flat_routes(main.app) if getattr(r, "path", None) and hasattr(r, "methods")]


def _classify(route):
    path = route.path
    if _min_role(route):
        return "role"
    if _needs_api_key(route):
        return "api_key"
    if _needs_device_token(route):
        return "device_token"
    if path == "/obs/v1/enrol":
        # Unauthenticated by necessity: the one-time enrolment code *is* the authentication,
        # and the device it can create is `pending` -- which receives no command until an admin
        # approves it. So the most this route grants is a row awaiting a human decision.
        return "enrolment_code"
    if path == "/events":
        # R1.3: the HMAC over the raw body is the authorisation, checked before anything is
        # parsed or written. A role would be meaningless -- the caller is the SaaS platform.
        return "hmac"
    if path.startswith(CREATOR_PREFIXES):
        return "creator_token"
    if path in PUBLIC:
        return "public"
    return "UNPROTECTED"


#: Admin-area routes that can be fetched without inventing path parameters, which is what the
#: behavioural half needs. Rendered once: the route table does not change between examples.
FETCHABLE = sorted(
    {r.path for r in ROUTES
     if r.path.startswith("/admin") and "{" not in r.path and "GET" in (r.methods or set())}
)


# ---------------- the structural half (R18.4, R18.5) ----------------

def test_every_route_is_accounted_for():
    """R18.5. A route protected by nothing at all lands in no category and fails here.

    This is the assertion that keeps working after the feature is done: it reads the live route
    table, so a route added next month is covered without anybody remembering this file.
    """
    unprotected = sorted({(r.path, ",".join(sorted(r.methods or [])))
                          for r in ROUTES if _classify(r) == "UNPROTECTED"})
    assert unprotected == [], unprotected


def test_every_admin_route_carries_a_role():
    """R9.9, R12.8, R16.8, R18.4, and the steering rule in one assertion."""
    missing = sorted({r.path for r in ROUTES
                      if r.path.startswith("/admin") and not _min_role(r)})
    assert missing == [], missing


def test_the_obs_agent_surface_is_exactly_the_device_token_routes():
    """The agent-facing routes, enumerated, so a new one has to be a visible edit here.

    These carry no role because the caller is an enrolled workstation rather than a person, and
    `require_device` admits only an approved, unrevoked device with an unexpired token. The
    enrolment route is listed separately because it is the one that cannot be authenticated at
    all -- the code is the credential, and what it creates is a device awaiting approval.
    """
    device = sorted({r.path for r in ROUTES if _classify(r) == "device_token"})
    assert device == [
        "/obs/v1/commands",
        "/obs/v1/commands/{command_id}/result",
        "/obs/v1/heartbeat",
        "/obs/v1/recordings",
        "/obs/v1/uploads",
        "/obs/v1/uploads/{upload_id}/chunk",
        "/obs/v1/uploads/{upload_id}/complete",
    ], device
    assert sorted({r.path for r in ROUTES if _classify(r) == "enrolment_code"}) == \
        ["/obs/v1/enrol"]
    # And none of them is in the admin area, so none of them can reach an operator surface.
    for path in device:
        assert not path.startswith("/admin"), path


def test_the_creator_portal_is_the_only_person_facing_route_without_a_role():
    """R18.2, R18.5: the single documented exception, asserted as being the only one."""
    creator = sorted({r.path for r in ROUTES if _classify(r) == "creator_token"})
    assert creator == ["/contract/{token}", "/p/{token}", "/p/{token}/confirm-link"], creator
    for path in creator:
        assert not any(_min_role(r) for r in ROUTES if r.path == path), path


def test_no_admin_route_is_reachable_by_a_machine_key_alone():
    """An API key is n8n's credential, not a person's. A route that accepted it *instead of* a
    role would let the scheduler reach an admin surface."""
    both = sorted({r.path for r in ROUTES
                   if r.path.startswith("/admin") and _needs_api_key(r) and not _min_role(r)})
    assert both == [], both


@pytest.mark.parametrize("path,role", [
    ("/admin/unmatched", "admin"),
    ("/admin/unmatched/confirm", "admin"),
])
def test_the_routes_this_feature_added_declare_the_role_the_task_specifies(path, role):
    """Task 9.2 states `Depends(require_admin)` for the confirmation action; R9.9 states admin
    or above for the queue."""
    declared = {_min_role(r) for r in ROUTES if r.path == path}
    assert declared == {role}, (path, declared)


def test_the_public_list_names_only_routes_that_exist():
    """A stale entry here would silently widen what the accounting above forgives."""
    live = {r.path for r in ROUTES}
    assert sorted(set(PUBLIC) - live) == []


# ---------------- the behavioural half: the property ----------------

def _client_at(role):
    tag = _RUN + secrets.token_hex(3)
    seed = one("SELECT org_id FROM users ORDER BY id LIMIT 1")
    user = one("INSERT INTO users (email,name,role,active,org_id)"
               " VALUES (%s,%s,%s,true,%s) RETURNING id",
               ("rr-" + tag + "@x.test", "Role " + role, role, seed["org_id"]))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), user))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


@pytest.fixture(scope="module")
def clients():
    """One signed-in client per role, built once.

    Per role rather than per example on purpose: Hypothesis re-executes an example while
    shrinking, and a fixture that inserted a user per execution would add rows to `users` in
    proportion to the search, not to the property.
    """
    return {role: _client_at(role) for role in ROLE_RANK}


def _declared(path):
    declared = {_min_role(r) for r in ROUTES if r.path == path and _min_role(r)}
    assert len(declared) == 1, (path, declared, "one path declaring two minimums")
    return declared.pop()


@settings(max_examples=80, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(path=st.sampled_from(FETCHABLE), role=st.sampled_from(sorted(ROLE_RANK)))
def test_a_role_below_the_declared_minimum_is_refused(clients, path, role):
    """Property 25, the direction that matters: under the minimum is 403.

    403 specifically -- not a redirect, and not a 200 carrying an empty page. A page that
    rendered itself blank for an unauthorised role would be a disclosure decision made by a
    template instead of by the authorisation layer.

    THE CONVERSE IS DELIBERATELY NOT ASSERTED HERE. The first draft also claimed that a role at
    or above the minimum is never refused, and it failed immediately on `/admin/tasks/new`,
    which declares `require_viewer` and then raises 403 unless `is_manager(user)`. That is a
    capability check layered on a role floor, not a bug, so the declared minimum is a lower
    bound on reaching the handler rather than a promise of being served. The reachability claim
    survives as `test_an_owner_is_never_refused`, below, which outranks every capability.
    """
    needed = _declared(path)
    response = clients[role].get(path, follow_redirects=False)
    if ROLE_RANK[role] < ROLE_RANK[needed]:
        assert response.status_code == 403, (path, role, needed, response.status_code)


@settings(max_examples=60, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(path=st.sampled_from(FETCHABLE))
def test_an_owner_is_never_refused(clients, path):
    """The reachability half. Without it, `require_role("owner")` on everything would pass the
    refusal property perfectly while locking the product's own staff out of it."""
    response = clients["owner"].get(path, follow_redirects=False)
    assert response.status_code != 403, (path, response.status_code)


def test_a_handler_may_enforce_more_than_it_declares_and_one_does():
    """Recorded rather than smoothed over, because it is the exception that shapes the property.

    `/admin/tasks/new` sits behind `require_viewer` and then refuses anyone `is_manager` says no
    to. Nothing about the route table reveals that, so a reader comparing declarations against
    behaviour needs this named. If the declaration is ever raised to match the enforcement, this
    test fails and says so -- which is the right outcome, since the two agreeing is an
    improvement that should be a deliberate edit.
    """
    assert _declared("/admin/tasks/new") == "viewer"
    source = (os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(source, "growth_api", "app", "tasks.py"), encoding="utf-8") as fh:
        body = fh.read()
    assert "if not is_manager(user):" in body, "the capability check this test documents is gone"


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(path=st.sampled_from(FETCHABLE))
def test_a_signed_out_visitor_is_sent_to_sign_in_rather_than_refused(path):
    """R18.4. Anonymous is not a role: a GET with no session redirects to /login, so a bookmarked
    admin page is a sign-in prompt and never a 403 a person cannot act on."""
    response = TestClient(main.app).get(path, follow_redirects=False)
    assert response.status_code == 303, (path, response.status_code)
    assert "/login" in response.headers.get("location", "")
