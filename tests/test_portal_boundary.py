"""The import boundary, the facts interpolation and the masking exemption, as example tests.

Feature: saas-data-integration
Validates: Requirements 14.6, 15.1, 15.6, 15.7, 17.6

These are examples rather than properties because each asserts a single structural fact that
does not vary: an import graph, a file naming a view, a documented upgrade path. Generating
inputs would add nothing a fixed assertion does not already pin down.

The import-boundary test reads the source rather than the module namespace alone. A re-export
would hide from `hasattr` while still handing the portal a query handle, and an import added in
a later edit is exactly the regression this is here to catch.
"""
import ast
import html
import os
import secrets
from pathlib import Path

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, main, migrate, portal, scope  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.mask import mask_email  # noqa: E402

from creator_planting import fixed_creator, plant  # noqa: E402

APP_DIR = Path(portal.__file__).parent
REPO_ROOT = APP_DIR.parents[1]


@pytest.fixture(scope="module")
def client():
    migrate.run()
    # An owner has to exist before a role session can borrow its org, and the users table
    # is truncated by other modules in the suite, so this cannot be assumed.
    auth.bootstrap_owner()
    return TestClient(main.app)


def _imported_names(path: Path) -> set:
    """Every module name the file imports, including the dotted members of a from-import."""
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            names.add(base)
            names.update(base + "." + a.name for a in node.names)
    return names


def test_the_portal_holds_no_database_handle():
    """R15.1, R15.6. The import graph is the mechanism, so it is asserted directly.

    A portal able to reach `q` could issue a read with no affiliate predicate, and no amount of
    care in the handler would make that unreachable. Both halves are checked: nothing named `db`
    is imported, and no query helper is bound in the module namespace.
    """
    imported = _imported_names(Path(portal.__file__))
    assert not {n for n in imported if n.split(".")[-1] == "db"}, sorted(imported)
    for helper in ("q", "one", "conn"):
        assert not hasattr(portal, helper), ("the portal holds a query helper", helper)


def test_scope_is_the_only_module_issuing_creator_scoped_sql():
    """R15.1. `creator_commission_rows` is the creator-facing view, so the module naming it is
    the module reading creator rows. Exactly one does, and that one is the gated accessor."""
    naming = sorted(f.name for f in APP_DIR.glob("*.py")
                    if "creator_commission_rows" in f.read_text(encoding="utf-8"))
    assert naming == ["scope.py"], naming


def test_row_level_security_is_recorded_as_the_upgrade_path():
    """R15.7. Recorded in both places a reader would look: the module that enforces the
    guarantee today, and the README."""
    assert "row-level security" in (scope.__doc__ or "").lower()
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
    assert "row-level security" in readme


def test_every_portal_claim_comes_from_product_facts(client):
    """R14.6. The claims are interpolated and the source holds none of them as a literal, so
    editing the facts file changes the page and the page cannot drift from the facts."""
    markup = client.get("/p/" + plant(fixed_creator("facts", 100_000))).text
    claims = list(portal.FACTS["do_not_claim"]) + [portal.FACTS["india_note"]]
    assert claims, "product_facts.json carries no claims to check"
    source = Path(portal.__file__).read_text(encoding="utf-8")
    for claim in claims:
        assert html.escape(claim) in markup or claim in markup, ("claim not rendered", claim)
        assert claim not in source, ("a claim is hardcoded in portal.py", claim)


def _session_for(role: str) -> TestClient:
    """A signed-in client at `role`, built by inserting the row and the session directly.

    The invite and join flow would exercise team management, which is not what this test is
    about. `org_id` is copied from an existing user rather than defaulted, so this keeps working
    whatever the column default turns out to be.
    """
    tag = secrets.token_hex(4)
    seed = one("SELECT org_id FROM users ORDER BY id LIMIT 1")
    user = one("INSERT INTO users (email,name,role,active,org_id)"
               " VALUES (%s,%s,%s,true,%s) RETURNING id",
               ("r176-" + tag + "@x.test", "Role " + role, role, seed["org_id"]))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), user))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def test_the_admin_area_shows_the_unmasked_address_only_from_admin_upward(client):
    """R17.6. The admin area is the readable path for a referred address, and it is readable
    from admin upward only.

    A viewer keeps the review page, because the queue is part of their work, but reads the
    masked form. The action form is withheld below admin as well: POST /admin/attributions is
    already require_admin, so there it is a control that cannot fire, and rendering it would
    have put the real address back on the page inside a hidden input.
    """
    subject = fixed_creator("r176-" + secrets.token_hex(3), 100_000)
    plant(subject)
    address = one("SELECT user_email FROM attributions WHERE user_email LIKE %s"
                  " ORDER BY attributed_at DESC LIMIT 1",
                  ("%@" + subject.domain,))["user_email"]
    q("UPDATE attributions SET status='flagged', flag_reason='under review'"
      " WHERE user_email=%s", (address,))

    for role in ("admin", "owner"):
        page = _session_for(role).get("/admin/affiliates")
        assert page.status_code == 200, (role, page.status_code)
        assert address in page.text, ("the unmasked address is withheld from " + role)

    for role in ("viewer", "editor"):
        page = _session_for(role).get("/admin/affiliates")
        assert page.status_code == 200, (role, page.status_code)
        assert address not in page.text, ("a full address reached " + role)
        assert html.escape(mask_email(address)) in page.text, ("no masked address for " + role)
        assert "/admin/attributions" not in page.text, ("an admin-only form rendered for " + role)
