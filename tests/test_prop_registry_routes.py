"""Property 3: the registry and the application route table agree.

Feature: unified-platform-integration
Property 3: Registry to route consistency
Validates: Requirements 2.1, 3.3, 3.5, 3.7, 5.8, 5.9, 5.10

Metamorphic: the registry varies while the route table is held fixed. Every generated key is
prefixed so it can never shadow a shipped one, and the generated registry is bound into
registry.BY_KEY for the duration of one example, which is what the parameterised
/admin/products/{key} handler reads.

No probe runs. readiness._run_probe answers not_configured for a key with no connector, and a
generated key never has one, so a product page renders its unconfigured branch without
touching the network.

Needs a database: every assertion here goes through a signed-in session.
"""
import dataclasses
import os

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import main, nav, registry  # noqa: E402
from growth_api.app.auth import ROLE_RANK  # noqa: E402
from growth_api.app.db import q  # noqa: E402
from tests._routes import flat_routes  # noqa: E402

from nav_strategies import ROLES, entries  # noqa: E402

REAL_BY_KEY = dict(registry.BY_KEY)
REAL_REGISTRY = registry.REGISTRY

ROUTE_ROLES = ("admin", "owner")


def _prefixed(entry, route_min_role):
    """Rewrite a generated entry so its key, route and env names cannot collide with a
    shipped product. Validation rule 5 requires a native route role of admin or above, so
    route_min_role is drawn from that set rather than from all four roles."""
    key = "gen_" + entry.key
    patch = {"key": key, "vendored_dir": key + "-main"}
    if entry.tier == "native":
        patch["route"] = "/admin/products/" + key
        patch["route_min_role"] = route_min_role
        patch["base_env"] = key.upper() + "_BASE_URL"
        patch["probe_path_env"] = key.upper() + "_PROBE_PATH"
        patch["probe_secret_envs"] = (key.upper() + "_TOKEN",)
    elif entry.tier == "linked":
        patch["base_env"] = key.upper() + "_BASE_URL"
        patch["probe_path_env"] = key.upper() + "_PROBE_PATH"
    return dataclasses.replace(entry, **patch)


GEN_ENTRY = st.builds(_prefixed, entries(), st.sampled_from(ROUTE_ROLES))


def registries(min_size=1, max_size=5):
    """A registry with distinct keys, as validate_registry would already have guaranteed."""
    return st.lists(GEN_ENTRY, min_size=min_size, max_size=max_size).map(
        lambda es: tuple({e.key: e for e in es}.values())
    )


GET_ROUTES = tuple(
    route
    for route in flat_routes(main.app)
    if hasattr(route, "path_regex") and "GET" in (getattr(route, "methods", None) or set())
)


def _resolves(href):
    """True when href is matched by some GET route in the live application route table."""
    return any(route.path_regex.fullmatch(href) for route in GET_ROUTES)


def _anon():
    return TestClient(main.app)


def _invite(owner, email, role):
    posted = owner.post(
        "/admin/team", data={"name": role.title(), "email": email, "role": role},
        follow_redirects=False,
    )
    assert posted.status_code == 303, posted.status_code
    link = posted.headers["location"].split("link=")[1].split("&")[0]
    return "/invite/" + link.rsplit("/invite/", 1)[1]


def _join(path, password="a-strong-pass-123"):
    client = _anon()
    joined = client.post(
        path, data={"password": password, "password2": password}, follow_redirects=False
    )
    assert joined.status_code == 303, joined.status_code
    return client


@pytest.fixture(scope="module")
def clients():
    """One signed-in client per role, built once. Module-scoped because Hypothesis re-enters
    the test body per example, and a per-example invite flow would dominate the runtime."""
    from growth_api.app import auth, migrate

    migrate.run()
    q("TRUNCATE users, sessions, login_attempts, audit_log RESTART IDENTITY CASCADE")
    auth.bootstrap_owner()
    owner = _anon()
    signed_in = owner.post(
        "/login", data={"login": "admin", "password": "p"}, follow_redirects=False
    )
    assert signed_in.status_code == 303, signed_in.status_code
    built = {"owner": owner}
    for role in ("admin", "editor", "viewer"):
        built[role] = _join(_invite(owner, role + "@example.test", role))
    return built


def _install(generated):
    """Bind a generated registry into the lookup that the product routes read."""
    registry.REGISTRY = REAL_REGISTRY + tuple(generated)
    merged = dict(REAL_BY_KEY)
    merged.update({entry.key: entry for entry in generated})
    registry.BY_KEY = merged


def _restore():
    registry.REGISTRY = REAL_REGISTRY
    registry.BY_KEY = dict(REAL_BY_KEY)


def _hrefs(role, generated):
    """Every href the sidebar renders for this role against this registry."""
    groups, _active = nav.build_nav(role, registry=generated)
    return [item.href for group in groups for item in group.items if item.href]


def test_the_route_table_was_actually_collected():
    """Guard. An empty GET_ROUTES would make the resolution property vacuously true."""
    assert len(GET_ROUTES) > 20, len(GET_ROUTES)
    assert _resolves("/admin")
    assert not _resolves("/no/such/path/at/all")


@settings(max_examples=150, deadline=None)
@given(role=st.sampled_from(ROLES), generated=registries())
def test_every_rendered_href_resolves_to_a_get_route(role, generated):
    """R2.1, R3.3. The sidebar cannot offer a link the application does not serve."""
    for href in _hrefs(role, generated):
        assert _resolves(href), href


@settings(max_examples=25, deadline=None)
@given(role=st.sampled_from(ROLES), generated=registries())
def test_every_rendered_href_answers_without_a_404(clients, role, generated):
    """R2.1, R3.3, R5.8. A rendered href is reachable by the role it was rendered for: the
    sidebar is a promise, and a 404 or a 403 on an offered link would break it."""
    _install(generated)
    try:
        for href in _hrefs(role, generated):
            answer = clients[role].get(href, follow_redirects=False)
            assert answer.status_code != 404, (role, href)
            assert answer.status_code in (200, 303), (role, href, answer.status_code)
    finally:
        _restore()


@settings(max_examples=25, deadline=None)
@given(generated=registries(min_size=1, max_size=3))
def test_a_native_route_refuses_a_role_below_its_recorded_minimum(clients, generated):
    """R3.3, R5.9, R5.10. The recorded minimum is enforced at the route, not only hidden in
    the sidebar, so guessing the URL buys nothing."""
    native = [entry for entry in generated if entry.tier == "native"]
    _install(generated)
    try:
        for entry in native:
            needed = ROLE_RANK[entry.route_min_role]
            for role, rank in sorted(ROLE_RANK.items()):
                if role not in clients or rank >= needed:
                    continue
                answer = clients[role].get(entry.route, follow_redirects=False)
                assert answer.status_code == 403, (role, entry.key, answer.status_code)
    finally:
        _restore()


@settings(max_examples=25, deadline=None)
@given(generated=registries(min_size=1, max_size=3))
def test_an_unauthenticated_get_is_redirected_not_refused(generated):
    """R5.8. A signed-out visitor is sent to the login page, and the 303 carries no hint of
    whether the key exists, so the redirect doubles as the answer for an unknown product."""
    _install(generated)
    try:
        for entry in generated:
            if entry.tier != "native":
                continue
            answer = _anon().get(entry.route, follow_redirects=False)
            assert answer.status_code == 303, (entry.key, answer.status_code)
            assert "/login" in answer.headers["location"]
    finally:
        _restore()


@settings(max_examples=25, deadline=None)
@given(generated=registries(min_size=1, max_size=4))
def test_a_declared_product_has_no_link_and_no_route(clients, generated):
    """R3.5, R3.7. A backlog product is named in the sidebar but is not a link, and its would
    be route answers 404 for an admin, which is also the answer for a key that was never
    registered. The two cases are deliberately indistinguishable."""
    declared = [entry for entry in generated if entry.tier == "declared"]
    _install(generated)
    try:
        rendered = set(_hrefs("owner", generated))
        for entry in declared:
            route = "/admin/products/" + entry.key
            assert route not in rendered, entry.key
            assert clients["owner"].get(route).status_code == 404, entry.key
        unknown = clients["owner"].get("/admin/products/definitely_not_registered")
        assert unknown.status_code == 404
    finally:
        _restore()