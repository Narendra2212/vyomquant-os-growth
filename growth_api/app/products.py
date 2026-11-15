"""Product pages and the hand-off redirect.

Requirement 3. Two routes per product, both admin-guarded:

  GET /admin/products/{key}  the Growth OS page for one product
  GET /go/{key}              redirect to the product own UI

The redirect exists to satisfy two criteria that a plain anchor cannot satisfy together: R3.4
wants a working hand-off control, and R3.8 forbids the configured base URL appearing in the
page body. The page therefore links to a Growth OS relative path, and the origin is resolved
server-side at redirect time. No credential and no Growth OS session token travels onward.
"""
from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from . import errors, integrations, readiness, registry
from .auth import ROLE_RANK, current_user
from .common import require_admin
from .safe import Reason, safe_detail

router = APIRouter(tags=["products"])

#: Readiness states that mean the product is worth calling.
_USABLE = ("connected",)

#: Products whose page is richer than the generic read-action panels. Consulted *in place of*
#: `_read_panels`, not in addition to it: validation rule 5 fixes a native route at
#: `/admin/products/<key>`, so a product with a purpose-built page has to *be* that page rather
#: than sit beside it. A key absent here renders the generic panels, which is every other
#: product.
_PANEL_RENDERERS: dict[str, Callable[[object], str]] = {"sentry": errors.render_panel}


def _entry_or_404(key: str):
    """The registry entry for a routable product, else 404.

    A Tier_Declared product has no route at all (R3.5), and an unknown key is indistinguishable
    from one (R3.7), so both answer 404 rather than revealing which is which.
    """
    entry = registry.get(key)
    if entry is None or entry.tier == "declared":
        raise HTTPException(status_code=404, detail="Unknown product")
    return entry


def _enforce_entry_role(entry) -> None:
    """Exact role check on top of the admin decorator floor (R3.3, R5.10).

    require_admin establishes that the caller is at least an admin. Validation rule 5 holds that
    a native route records a minimum role of admin or above, so this check only ever tightens.
    """
    user = current_user()
    needed = entry.route_min_role or "admin"
    if not user or ROLE_RANK.get(user["role"], 0) < ROLE_RANK.get(needed, 99):
        raise HTTPException(status_code=403, detail="Your role cannot open this product.")


def _state_pill(record) -> str:
    from .ui import esc

    if record is None:
        return '<span class="pill warn">Status unknown</span>'
    style = "ok" if record.state == "connected" else ("warn" if record.state == "not_configured" else "bad")
    label = record.state.replace("_", " ").title()
    return f'<span class="pill {style}">{esc(label)} - {record.age_seconds}s ago</span>'


def _read_panels(entry) -> str:
    """Render each registered read action, or a notice explaining why it could not render."""
    from .ui import esc

    panels = []
    for action in entry.read_actions:
        try:
            result = integrations.run_integration_action(entry.key, action)
            rows = result.get("data") if isinstance(result, dict) else None
            count = len(rows) if isinstance(rows, list) else "-"
            panels.append(
                f'<div class="card"><h2>{esc(action.replace("_", " ").title())}</h2>'
                f'<p class="muted">Records returned: {esc(count)}</p></div>'
            )
        except HTTPException as exc:
            reason = Reason.AUTH_REJECTED if exc.status_code in (401, 403, 502) else Reason.PROBE_ERROR
            note = safe_detail(reason, http_status=exc.status_code, check_vars=list(entry.probe_secret_envs))
            panels.append(
                f'<div class="card"><h2>{esc(action.replace("_", " ").title())}</h2>'
                f'<p class="muted">{esc(note)}</p></div>'
            )
    return "".join(panels)


@router.get("/admin/products/{key}", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def product_page(key: str) -> str:
    from .ui import admin_page, esc

    entry = _entry_or_404(key)
    _enforce_entry_role(entry)
    record = readiness.get_or_refresh(entry.key)

    head = (
        f'<div class="row" style="justify-content:space-between"><h1>{esc(entry.label)}</h1>'
        f"{_state_pill(record)}</div>"
        f'<p class="muted">{esc(entry.purpose)}</p>'
        f'<p class="muted">Integration depth: {esc(entry.tier_text)}. Pinned version {esc(entry.version)}.</p>'
    )

    caution = ""
    if entry.can_message_people:
        caution = (
            '<div class="warnbox">Growth OS governs only the sends it initiates. Somebody signed '
            'in to this product directly can send without the compliance gate and without '
            "approval.</div>"
        )

    if entry.tier == "linked":
        body = head + caution + (
            f'<div class="card"><p>This product is used in its own interface.</p>'
            f'<a class="btn" href="/go/{esc(entry.key)}" target="_blank" rel="noopener noreferrer">'
            f"Open {esc(entry.label)}</a></div>"
        )
        return admin_page(entry.label, body, entry.key)

    if record is None or record.state not in _USABLE:
        missing = list(entry.probe_secret_envs) + ([entry.base_env] if entry.base_env else [])
        note = safe_detail(Reason.NOT_CONFIGURED, check_vars=missing)
        body = head + caution + f'<div class="warnbox">{esc(note)}</div>'
        return admin_page(entry.label, body, entry.key)

    render = _PANEL_RENDERERS.get(entry.key, _read_panels)
    return admin_page(entry.label, head + caution + render(entry), entry.key)


@router.get("/go/{key}", dependencies=[Depends(require_admin)])
def hand_off(key: str) -> RedirectResponse:
    """Resolve the product origin server-side and redirect, carrying nothing with it."""
    entry = _entry_or_404(key)
    _enforce_entry_role(entry)
    base = integrations._safe_base(integrations._env(entry.base_env))
    if not base:
        raise HTTPException(
            status_code=424,
            detail=safe_detail(Reason.NOT_CONFIGURED, check_vars=[entry.base_env] if entry.base_env else []),
        )
    target = base + (entry.handoff_path or "/")
    response = RedirectResponse(url=target, status_code=302)
    # Nothing from the Growth OS session goes onward: no cookie, no credential, no referrer.
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.post("/admin/products/sentry/issues/{issue_id}/resolve",
             dependencies=[Depends(require_admin)])
def resolve_sentry_issue(issue_id: str) -> RedirectResponse:
    """Resolve one Shared_Sentry_Project issue and return to the page (R20.5, R20.9).

    Two checks, as everywhere else in this module: `require_admin` is the floor, and
    `_enforce_entry_role` reads the minimum role the registry recorded for the Sentry route, so
    the guard tightens with the registry instead of restating a literal.

    Named for Sentry rather than parameterised by key. There is one Error_Bridge, and a generic
    `/admin/products/{key}/issues/...` route would advertise an issue API for every product that
    has none.
    """
    entry = _entry_or_404("sentry")
    _enforce_entry_role(entry)
    user = current_user()
    errors.resolve(issue_id, actor_id=user["id"] if user else None)
    return RedirectResponse(entry.route or "/admin/products/sentry", status_code=303)
