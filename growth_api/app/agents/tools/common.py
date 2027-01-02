"""Small helpers shared by tool modules."""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from ..tool_registry import Context, ToolFailure


def home_org(ctx: Context) -> None:
    """Contacts, drafts, payments, affiliates and product events predate organisations and belong to
    the home one. Any other organisation is refused rather than shown company-wide rows."""
    from ...orgs import DEFAULT_ORG_ID

    if ctx.org_id != DEFAULT_ORG_ID:
        raise ToolFailure("not_available", "This data belongs to another organisation.")


def plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pseudonym(email: str) -> str:
    """A stable reference to a person that is not their address."""
    return "cust_" + hashlib.sha256(email.strip().lower().encode()).hexdigest()[:12]


def person(ctx: Context) -> dict:
    """The user an internal record is created for: the task's creator."""
    from ...db import one

    row = one("""SELECT u.id, u.name, u.email, u.role, u.org_id FROM tasks t
                 JOIN users u ON u.id = t.created_by WHERE t.id = %s""", (ctx.task["task_id"],))
    if row is None:
        raise ToolFailure("no_owner", "The task has no owner.")
    return row
