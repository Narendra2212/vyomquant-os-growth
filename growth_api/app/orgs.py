"""Organisation scoping for everything added by the Growth OS expansion.

Growth OS began as one company's back office, so `contacts`, `drafts`, `affiliates`,
`payments` and every view in `010_views.sql` are global. Migrating those is a project of its
own (docs/growth-os-expansion.md, blocker B1). What this module provides is the boundary for
the *new* tables, which all carry `org_id NOT NULL`.

The rule the new modules follow, and the reason this module is three functions rather than a
framework: **an organisation id is read from the signed-in user, never from a request
parameter.** A path or form field naming an organisation is the vulnerability; a column read
from the session's user row cannot be forged by the requester.

`require_org()` is the accessor every new query uses. It raises rather than falling back to the
home organisation, because a silent fallback is how a query that lost its predicate still
returns rows.
"""
from __future__ import annotations

from fastapi import HTTPException

from .auth import current_user
from .db import one

#: The organisation `012` seeds and every pre-expansion user belongs to. Named rather than
#: spelled `1` at call sites so the day a second organisation exists, the literal is in one
#: place and `grep DEFAULT_ORG_ID` finds every assumption that there is only one.
DEFAULT_ORG_ID = 1


def current_org_id() -> int | None:
    """The signed-in user's organisation, or None outside an authenticated request.

    Returns None rather than raising so a renderer that runs without a request context -- the
    unauthenticated `ui.admin_page` path has a test for exactly that -- does not blow up.
    Query callers want `require_org`.
    """
    user = current_user()
    if not user:
        return None
    org_id = user.get("org_id")
    return int(org_id) if org_id is not None else None


def require_org() -> int:
    """The signed-in user's organisation, or 403.

    Every new-module query takes its predicate from here. The 403 rather than a fallback to
    `DEFAULT_ORG_ID` is deliberate: a fallback would let a query that reached this function
    without a user run against the home organisation's rows.
    """
    org_id = current_org_id()
    if org_id is None:
        raise HTTPException(403, "No organisation in scope. Sign in again.")
    return org_id


def org_name(org_id: int) -> str:
    """Display name for an organisation. Empty string when it does not resolve."""
    row = one("SELECT name FROM organisations WHERE id = %s", (org_id,))
    return row["name"] if row else ""
