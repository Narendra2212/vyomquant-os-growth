"""Error_Bridge: the issue list, the resolve action, and what the page is honest about.

Feature: saas-data-integration
Validates: Requirements 20.4, 20.5, 20.6, 20.7, 20.9

`call_action` is stubbed throughout, so nothing here reaches Sentry. The stub records what it
was asked for, which is what makes the path parameter, the query and the method assertable
rather than assumed.

The origin tests carry most of the weight. Origin is the one field the provider does not hand
over directly -- it is read from a tag that most existing issues do not carry -- so "unknown" is
the common answer and the tests say so in both directions: each readable shape resolves, and
every unreadable one reports UNKNOWN rather than guessing from `culprit` or `platform`.

Needs a database for the audit row and the role sessions.
"""
import os
import secrets
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, errors, main, migrate, products, registry  # noqa: E402
from growth_api.app.actions import ACTIONS  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

ORG = "vyomquant-test-org"
TOKEN = "sentry-auth-token-value"
ORIGIN_URL = "https://sentry.example"


def _row(issue_id="101", title="KeyError in payout", count="7", system="saas",
         first="2031-03-01T10:00:00Z", last="2031-03-07T11:30:00Z"):
    """One Sentry issue row, in the shape the issues list returns."""
    row = {"id": issue_id, "title": title, "count": count,
           "firstSeen": first, "lastSeen": last}
    if system is not None:
        row["tags"] = [{"key": "system", "value": system}]
    return row


class _Stub:
    """Records each call_action invocation and serves a canned result."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result if result is not None else (200, [])
        self.error = None

    def __call__(self, provider, action, *, path_params=None, query=None, payload=None,
                 timeout=10):
        self.calls.append({"provider": provider, "action": action,
                           "path_params": dict(path_params or {}),
                           "query": dict(query or {}), "payload": payload})
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture
def stub(monkeypatch):
    """A configured org and token, and call_action replaced in the errors namespace."""
    monkeypatch.setenv("SENTRY_ORG_SLUG", ORG)
    monkeypatch.setenv("SENTRY_BASE_URL", ORIGIN_URL)
    monkeypatch.setenv("SENTRY_AUTH_TOKEN", TOKEN)
    s = _Stub()
    monkeypatch.setattr(errors, "call_action", s)
    return s


def _session_for(role: str) -> TestClient:
    """A signed-in client at `role`, by inserting the user and session rows directly."""
    tag = secrets.token_hex(4)
    seed = one("SELECT org_id FROM users ORDER BY id LIMIT 1")
    user = one("INSERT INTO users (email,name,role,active,org_id)"
               " VALUES (%s,%s,%s,true,%s) RETURNING id",
               ("eb-" + tag + "@x.test", "Role " + role, role, seed["org_id"]))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), user))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client, user


@pytest.mark.parametrize("tags,expected", [
    ([{"key": "system", "value": "saas"}], "saas"),
    ([{"key": "system", "value": "growth-os"}], "growth-os"),
    ([{"key": "system", "topValues": [{"value": "saas"}]}], "saas"),
    ({"system": "growth-os"}, "growth-os"),
    ([{"key": "release", "value": "saas"}], errors.UNKNOWN),
    ([{"key": "system", "value": "mystery"}], errors.UNKNOWN),
    ([{"key": "system"}], errors.UNKNOWN),
    ([], errors.UNKNOWN),
    (None, errors.UNKNOWN),
    ("not a container", errors.UNKNOWN),
    ([{"key": "system", "value": 7}], errors.UNKNOWN),
])
def test_origin_is_read_from_the_tag_or_reported_unknown(tags, expected):
    """R20.4. Most existing issues carry no system tag, so UNKNOWN is the common answer. A tag
    value outside SYSTEMS also reports UNKNOWN: rendering an unvetted value as a system name
    would be a claim the module cannot support."""
    issue = {"id": "1"}
    if tags is not None:
        issue["tags"] = tags
    assert errors._origin(issue) == expected


@pytest.mark.parametrize("raw,expected", [
    ("42", 42), (42, 42), ("0", 0), (0, 0), (-5, 0), ("-5", 0),
    (None, 0), ("abc", 0), ({}, 0), ("", 0),
])
def test_the_event_count_is_coerced_not_cast(raw, expected):
    """Sentry reports `count` as a string in some versions and an int in others, so this
    coerces. An unreadable count is zero rather than a dropped row: a missing number must not
    hide an issue from the page."""
    assert errors._count(raw) == expected


@pytest.mark.parametrize("raw,ok", [
    ("2031-03-07T09:14:22.123456Z", True),
    ("2031-03-07T09:14:22Z", True),
    ("2031-03-07T09:14:22+05:30", True),
    ("2031-03-07T09:14:22", True),
    ("nope", False), ("", False), (None, False), (7, False),
])
def test_a_timestamp_parses_or_becomes_none(raw, ok):
    """The trailing Z is translated rather than relied upon: fromisoformat only learned to read
    it in 3.11."""
    assert (errors._timestamp(raw) is not None) is ok


def test_an_aware_timestamp_is_converted_before_it_is_labelled_utc():
    """Formatting an aware value in the offset it arrived with and writing UTC beside it would
    print 09:14 for an instant that is 03:44 UTC. A naive value gets no zone label at all."""
    ist = timezone(timedelta(hours=5, minutes=30))
    assert errors._when(datetime(2031, 3, 7, 9, 14, tzinfo=ist)) == "07 Mar 2031 03:44 UTC"
    assert errors._when(datetime(2031, 3, 7, 9, 14, tzinfo=timezone.utc)) == "07 Mar 2031 09:14 UTC"
    assert errors._when(datetime(2031, 3, 7, 9, 14)) == "07 Mar 2031 09:14"
    assert errors._when(None) == "-"


def test_the_issue_list_asks_the_org_endpoint_for_a_bounded_page(stub):
    """R20.4, R20.6. The org slug travels as a path parameter and the limit as a query. No
    is:unresolved query is sent: that endpoint applies it by default, and sending it would
    duplicate a provider default this module would then have to keep true."""
    stub.result = (200, [_row()])
    issues = errors.list_unresolved()
    assert len(stub.calls) == 1
    call = stub.calls[0]
    assert (call["provider"], call["action"]) == ("sentry", "list_issues")
    assert call["path_params"] == {"org_slug": ORG}
    assert call["query"] == {"limit": str(errors.DEFAULT_LIMIT)}
    assert all("unresolved" not in v for v in call["query"].values())
    assert len(issues) == 1


def test_every_documented_field_survives_the_parse(stub):
    """R20.4: title, originating system, event count, first seen and last seen."""
    stub.result = (200, [_row()])
    issue = errors.list_unresolved()[0]
    assert issue.id == "101"
    assert issue.title == "KeyError in payout"
    assert issue.origin == "saas"
    assert issue.event_count == 7
    assert issue.first_seen == datetime(2031, 3, 1, 10, 0, tzinfo=timezone.utc)
    assert issue.last_seen == datetime(2031, 3, 7, 11, 30, tzinfo=timezone.utc)


def test_a_row_with_no_id_is_dropped(stub):
    """It cannot be resolved, so a resolve control for it would be a button that always fails."""
    stub.result = (200, [_row(issue_id=""), _row(issue_id="7"), {"title": "no id at all"}])
    assert [i.id for i in errors.list_unresolved()] == ["7"]


@pytest.mark.parametrize("asked,sent", [(1, "1"), (10, "10"), (0, "1"), (-3, "1"), (5000, "100")])
def test_the_requested_limit_is_bounded(stub, asked, sent):
    """Bounded here so a caller passing a huge number gets a page rather than a provider 400."""
    errors.list_unresolved(limit=asked)
    assert stub.calls[0]["query"] == {"limit": sent}


def test_a_non_list_body_yields_no_issues(stub):
    """Sentry answers the issues endpoint with an array. Anything else is unusable, and an
    unusable body is an empty page rather than a traceback."""
    stub.result = (200, {"detail": "unexpected"})
    assert errors.list_unresolved() == []


def test_an_unset_org_slug_defers_and_names_the_variable(stub, monkeypatch):
    """R20.6. The slug is configuration, so a missing one is a 424 naming it rather than a call."""
    monkeypatch.delenv("SENTRY_ORG_SLUG")
    with pytest.raises(HTTPException) as exc:
        errors.list_unresolved()
    assert exc.value.status_code == 424
    assert "SENTRY_ORG_SLUG" in str(exc.value.detail)
    assert stub.calls == []


def test_resolving_sends_a_put_with_the_pinned_status(stub):
    """R20.5. The body goes through _validated_payload even though it is a literal built here,
    so the allow-list is a property of every write rather than of the admin route alone."""
    errors.resolve("555", actor_id=None)
    call = stub.calls[0]
    assert (call["provider"], call["action"]) == ("sentry", "resolve_issue")
    assert call["path_params"] == {"issue_id": "555"}
    assert call["payload"] == {"status": "resolved"}
    assert ACTIONS[("sentry", "resolve_issue")][0] == "PUT"


def test_resolving_records_the_acting_user(stub):
    """R20.5 names the acting user identifier, so the audit row carries it."""
    _client, user_id = _session_for("admin")
    marker = "audit-" + secrets.token_hex(4)
    errors.resolve(marker, actor_id=user_id)
    row = one("SELECT user_id, action, target, detail FROM audit_log"
              " WHERE target=%s ORDER BY id DESC LIMIT 1", (marker,))
    assert row is not None
    assert row["user_id"] == user_id
    assert row["action"] == "sentry_issue_resolved"
    assert "resolved" in row["detail"]


def test_a_failed_resolve_writes_no_audit_row(stub):
    """The audit row is written after the call. A line for a resolve that did not happen is
    worse than no line: it is the thing a later reader would trust. And no retry -- an admin
    clicked a button and is watching, so the honest answer is the failure."""
    marker = "audit-fail-" + secrets.token_hex(4)
    stub.error = HTTPException(status_code=502, detail="sentry API returned HTTP 500.")
    with pytest.raises(HTTPException):
        errors.resolve(marker, actor_id=None)
    assert len(stub.calls) == 1
    assert not q("SELECT 1 FROM audit_log WHERE target=%s", (marker,))


def test_the_panel_renders_every_documented_field_and_a_resolve_control(stub):
    """R20.4, R20.5. The five fields, and a form an admin can act on."""
    stub.result = (200, [_row(), _row(issue_id="102", title="Timeout in ingest", count="3",
                               system=None)])
    markup = errors.render_panel(registry.get("sentry"))
    assert "KeyError in payout" in markup
    assert "SaaS platform" in markup
    assert "unknown" in markup
    assert ">7<" in markup
    assert "01 Mar 2031 10:00 UTC" in markup
    assert "07 Mar 2031 11:30 UTC" in markup
    assert 'action="/admin/products/sentry/issues/101/resolve"' in markup
    assert 'action="/admin/products/sentry/issues/102/resolve"' in markup


def test_an_empty_project_renders_a_notice_not_an_empty_table(stub):
    stub.result = (200, [])
    markup = errors.render_panel(registry.get("sentry"))
    assert "Nothing unresolved" in markup
    assert "<table>" not in markup


def test_a_failure_renders_a_notice_carrying_no_token_or_origin(stub):
    """R20.7. The product page still answers: an unreachable Sentry is information an admin can
    act on, and a 500 on the page is not."""
    stub.error = HTTPException(status_code=502, detail="sentry rejected credentials (HTTP 401).")
    markup = errors.render_panel(registry.get("sentry"))
    assert "warnbox" in markup
    assert TOKEN not in markup
    assert "sentry.example" not in markup
    assert "SENTRY_AUTH_TOKEN" in markup


def test_an_unconfigured_org_names_the_variable_on_the_page(stub, monkeypatch):
    """A 424 passes its own detail through, because naming the variable to set is more useful
    than a generic probe error."""
    monkeypatch.delenv("SENTRY_ORG_SLUG")
    markup = errors.render_panel(registry.get("sentry"))
    assert "SENTRY_ORG_SLUG" in markup
    assert TOKEN not in markup


def test_the_sentry_page_uses_the_error_bridge_renderer():
    """Validation rule 5 fixes the Sentry route at /admin/products/sentry, so the Error_Bridge
    page has to be that page rather than sit beside it."""
    assert products._PANEL_RENDERERS["sentry"] is errors.render_panel
    assert set(products._PANEL_RENDERERS) == {"sentry"}


@pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
def test_the_resolve_route_refuses_below_admin(stub, role):
    """R20.9. Two guards: require_admin is the floor, and the entry check reads the minimum role
    the registry recorded, so the guard tightens with the registry rather than restating it."""
    client, _user = _session_for(role)
    answer = client.post("/admin/products/sentry/issues/101/resolve", follow_redirects=False)
    assert answer.status_code == 403, answer.status_code
    assert stub.calls == []


def test_an_anonymous_caller_cannot_resolve(stub):
    answer = TestClient(main.app).post("/admin/products/sentry/issues/101/resolve",
                                       follow_redirects=False)
    assert answer.status_code == 401, answer.status_code
    assert stub.calls == []


@pytest.mark.parametrize("role", ["admin", "owner"])
def test_an_admin_can_resolve_and_is_recorded(stub, role):
    """R20.5, R20.9. The acting user identifier comes from the session, not from the request."""
    client, user_id = _session_for(role)
    issue_id = secrets.token_hex(4)
    answer = client.post("/admin/products/sentry/issues/" + issue_id + "/resolve",
                         follow_redirects=False)
    assert answer.status_code == 303, answer.status_code
    assert answer.headers["location"] == "/admin/products/sentry"
    assert stub.calls and stub.calls[-1]["path_params"] == {"issue_id": issue_id}
    row = one("SELECT user_id FROM audit_log WHERE target=%s ORDER BY id DESC LIMIT 1",
              (issue_id,))
    assert row is not None and row["user_id"] == user_id


def test_the_recorded_minimum_role_is_what_is_enforced(stub, monkeypatch):
    """R20.9, and the reason the in-handler check exists at all.

    Sentry records `admin`, which equals the floor `require_admin` already establishes, so today
    the two guards agree and the second one proves nothing by itself. This raises the recorded
    minimum to `owner` and checks that an admin is then refused -- which is what makes the guard
    tighten with the registry rather than restate a literal that could drift from it.
    """
    import dataclasses

    entry = registry.get("sentry")
    stricter = dataclasses.replace(entry, route_min_role="owner")
    monkeypatch.setattr(registry, "get", lambda key: stricter if key == "sentry" else entry)

    admin_client, _ = _session_for("admin")
    refused = admin_client.post("/admin/products/sentry/issues/101/resolve",
                                follow_redirects=False)
    assert refused.status_code == 403, refused.status_code
    assert stub.calls == []

    owner_client, _ = _session_for("owner")
    allowed = owner_client.post("/admin/products/sentry/issues/101/resolve",
                                follow_redirects=False)
    assert allowed.status_code == 303, allowed.status_code
    assert len(stub.calls) == 1


class _Ready:
    """A connected readiness record, so the product page reaches its panel renderer."""

    state = "connected"
    age_seconds = 1


def test_the_sentry_product_page_renders_the_error_bridge(stub, monkeypatch):
    """The dispatch itself, not just the mapping. Asserting `_PANEL_RENDERERS["sentry"]` alone
    passes even when `product_page` ignores the map and calls `_read_panels` regardless, which
    is exactly the regression this catches: the generic renderer would call `list_issues` with
    no org slug and render a probe notice where the issue table belongs.
    """
    monkeypatch.setattr(products.readiness, "get_or_refresh", lambda key: _Ready())
    stub.result = (200, [_row(title="Dispatch marker issue")])

    client, _user = _session_for("admin")
    page = client.get("/admin/products/sentry")
    assert page.status_code == 200, page.status_code
    assert "Dispatch marker issue" in page.text
    assert "Unresolved issues" in page.text
    assert 'action="/admin/products/sentry/issues/101/resolve"' in page.text

    # The generic renderer would have asked for the read action without an org slug.
    assert [c["action"] for c in stub.calls] == ["list_issues"]
    assert stub.calls[0]["path_params"] == {"org_slug": ORG}
