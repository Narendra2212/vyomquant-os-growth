"""Layout smoke test for the sidebar (spec task 12.7).

Covers R2.13: every admin page carries the signed-in name, role and sign-out control, and the
active entry is marked. Exercised at the renderer rather than over HTTP, because test_growth.py
already covers the HTTP surface for these pages.
"""
import pytest

from growth_api.app import nav, ui
from growth_api.app.auth import CURRENT_USER, REQUEST_CTX, RequestCtx

Q = chr(34)


@pytest.fixture(autouse=True)
def _reset_identity():
    """These tests set a fake signed-in user (id 7) that exists in no table. Left set, it leaks
    into later test files, whose audit writes then fail on the users foreign key."""
    yield
    CURRENT_USER.set(None)
    REQUEST_CTX.set(None)


def _render(role, path, active, pending=0):
    CURRENT_USER.set({"id": 7, "email": "t@vyomquant.in", "name": "Tester", "role": role})
    REQUEST_CTX.set(RequestCtx(path, frozenset()))
    return ui.admin_page("Title", "<p>body</p>", active=active, pending=pending)


@pytest.mark.parametrize("key,href,role", [
    ("dashboard", "/admin", "viewer"),
    ("creators", "/admin/affiliates", "viewer"),
    ("studio", "/admin/studio", "editor"),
    ("approvals", "/approvals", "editor"),
    ("manual", "/admin/manual", "editor"),
    ("launch", "/admin/launch", "editor"),
    ("payouts", "/admin/payouts", "admin"),
    ("integrations", "/admin/integrations", "admin"),
    ("activity", "/admin/activity", "admin"),
    ("team", "/admin/team", "owner"),
    ("account", "/account", "viewer"),
])
def test_each_first_party_page_renders_and_marks_itself_active(key, href, role):
    page = _render(role, href, key)
    assert "<nav id=sidebar" in page
    assert "aria-current=" + Q + "page" + Q in page, key
    assert "<p>body</p>" in page


def test_layout_carries_identity_and_sign_out():
    page = _render("owner", "/admin", "dashboard")
    assert "Tester" in page
    assert "owner" in page
    assert "/logout" in page
    assert "Quant</span> Growth" in page


def test_unauthenticated_render_does_not_raise_and_shows_no_identity():
    CURRENT_USER.set(None)
    REQUEST_CTX.set(None)
    page = ui.admin_page("T", "<p>b</p>")
    assert "class=whoami" not in page
    assert "<nav id=sidebar" in page


def test_exactly_one_entry_is_active():
    page = _render("owner", "/approvals", "approvals")
    assert page.count("aria-current=" + Q + "page" + Q) == 1


def test_declared_products_are_not_links():
    """Retargeted from `sentry` to `glitchtip` (task 16.8).

    The entry is built inline, so this test passed either way -- which is the problem it had.
    Sentry became Tier_Native when the Error_Bridge landed, so an inline entry calling it
    `declared` asserted nothing false but told the next reader something untrue about the
    registry. GlitchTip is the error-tracking product that *is* still declared, retained as the
    alternative Sentry was chosen over, so it carries the same meaning and is now also accurate.
    """
    from growth_api.app.registry import RegistryEntry

    entry = RegistryEntry(
        key="glitchtip", label="GlitchTip", group="Alternatives", tier="declared",
        overlap_group="error_tracking", version="6.2", vendored_dir="glitchtip-master",
        purpose="Sentry-compatible error tracking with a lighter footprint.",
        backlog_reason="Withdrawn in favour of Sentry, which is the integrated error tracker;"
                       " kept as an alternative.",
    )
    item = nav._product_item(entry)
    assert item.href is None
    rendered = ui._render_item(item, "")
    assert "<a " not in rendered
    assert "class=planned" in rendered
