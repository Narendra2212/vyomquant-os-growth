"""Client workspaces: one organisation per client, and a switcher between them.

A workspace is an `organisations` row. Inside one, everything the content pipeline touches is
separate: connected social accounts and their tokens, destinations and groups, posts, media,
video projects, schedules, plugs, the comments inbox, API keys and webhooks. The platform app
credentials on Setup (Meta app, Google project, TikTok app, ...) are shared: one developer app
serves every client's accounts, which is how a scheduling tool is meant to use them.

Switching sets the user's `users.org_id`, which every query already reads through
`orgs.require_org()`, so no query had to change and there is no request parameter that names
an organisation. A user can switch only into a workspace they are a member of
(`org_memberships`).

What stays shared across workspaces: the CRM and email modules that predate organisations
(contacts, the older drafts studio, affiliates), and the app-wide settings on Setup.
"""
from __future__ import annotations

import re
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from .common import require_admin, require_owner, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

router = APIRouter()


def memberships(user_id: int) -> list[dict]:
    return q("""SELECT o.id, o.name, o.slug, o.created_at,
                       (SELECT count(*) FROM org_memberships m2 WHERE m2.org_id = o.id) AS members
                  FROM organisations o
                 WHERE o.active AND (o.id IN (SELECT org_id FROM org_memberships WHERE user_id = %s)
                       OR o.id = (SELECT org_id FROM users WHERE id = %s))
              ORDER BY o.id""", (user_id, user_id))


def is_member(user_id: int, org_id: int) -> bool:
    return bool(one("""SELECT 1 FROM org_memberships WHERE user_id = %s AND org_id = %s
                       UNION SELECT 1 FROM users WHERE id = %s AND org_id = %s""",
                    (user_id, org_id, user_id, org_id)))


def _slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "workspace"
    slug, n = base, 1
    while one("SELECT 1 FROM organisations WHERE slug = %s", (slug,)):
        n += 1
        slug = f"{base}-{n}"
    return slug


def create(user, name: str) -> dict:
    name = (name or "").strip()[:80]
    if len(name) < 2:
        raise ValueError("Give the workspace a name.")
    org = one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
              (name, _slug(name)))
    q("INSERT INTO org_memberships (user_id, org_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
      (user["id"], org["id"]))
    # Keep the user a member of the workspace they are in now, so they can switch back.
    q("""INSERT INTO org_memberships (user_id, org_id)
         SELECT id, org_id FROM users WHERE id = %s AND org_id IS NOT NULL
         ON CONFLICT DO NOTHING""", (user["id"],))
    return org


def switch(user, org_id: int) -> None:
    if not is_member(user["id"], org_id):
        raise HTTPException(403, "You are not a member of that workspace.")
    q("""INSERT INTO org_memberships (user_id, org_id)
         SELECT id, org_id FROM users WHERE id = %s AND org_id IS NOT NULL
         ON CONFLICT DO NOTHING""", (user["id"],))
    q("UPDATE users SET org_id = %s WHERE id = %s", (org_id, user["id"]))


def add_member(org_id: int, email: str) -> dict:
    u = one("SELECT id, name, email FROM users WHERE lower(email) = lower(%s) AND active",
            ((email or "").strip(),))
    if u is None:
        raise ValueError("No active user has that email. Invite them on Team first.")
    q("INSERT INTO org_memberships (user_id, org_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
      (u["id"], org_id))
    return u


def members(org_id: int) -> list[dict]:
    return q("""SELECT u.id, u.name, u.email, u.role, (u.org_id = %s) AS here
                  FROM users u WHERE u.active AND (u.org_id = %s OR u.id IN
                       (SELECT user_id FROM org_memberships WHERE org_id = %s))
              ORDER BY u.name""", (org_id, org_id, org_id))


def remove_member(org_id: int, user_id: int, actor_id: int) -> None:
    if user_id == actor_id:
        raise ValueError("You cannot remove yourself; switch to another workspace instead.")
    target = one("SELECT org_id FROM users WHERE id = %s", (user_id,))
    q("DELETE FROM org_memberships WHERE user_id = %s AND org_id = %s", (user_id, org_id))
    if target and target["org_id"] == org_id:
        other = one("""SELECT org_id FROM org_memberships WHERE user_id = %s
                       ORDER BY org_id LIMIT 1""", (user_id,))
        if other is None:
            raise ValueError("This is the person's only workspace; deactivate them on Team "
                             "instead.")
        q("UPDATE users SET org_id = %s WHERE id = %s", (other["org_id"], user_id))


def _flash(msg: str, error: str) -> str:
    return ((f"<div class=flash>{esc(msg)}</div>" if msg else "")
            + (f"<div class=badbox>{esc(error)}</div>" if error else ""))


@router.get("/admin/workspaces", response_class=HTMLResponse)
def page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    current = require_org()
    rows = "".join(
        f"<tr><td><b>{esc(w['name'])}</b>{' <span class=pill>current</span>' if w['id'] == current else ''}"
        f"</td><td class=muted>{int(w['members'])}</td><td>"
        + ("" if w["id"] == current else
           f'<form method=post action="/admin/workspaces/{w["id"]}/switch" style="display:inline">'
           f'<button class="btn ghost">Switch</button></form>')
        + "</td></tr>" for w in memberships(user["id"]))
    create_form = ("" if user["role"] != "owner" else """
<h2>New client workspace</h2>
<form method=post action="/admin/workspaces/new" class="card row" style="gap:10px;align-items:flex-end">
 <div style="flex:1"><label>Client or brand name</label><input name=name required maxlength=80></div>
 <label class=chk><input type=checkbox name=switch value=1 checked> switch to it now</label>
 <button>Create workspace</button></form>""")
    member_rows = "".join(
        f"<tr><td>{esc(m['name'])}</td><td class=muted>{esc(m['email'])}</td>"
        f"<td><span class=pill>{esc(m['role'])}</span></td><td>"
        + ("" if user["role"] not in ("owner", "admin") or m["id"] == user["id"] else
           f'<form method=post action="/admin/workspaces/members/{m["id"]}/remove" '
           f'style="display:inline"><button class="btn ghost">Remove</button></form>')
        + "</td></tr>" for m in members(current))
    add_form = ("" if user["role"] not in ("owner", "admin") else """
<form method=post action="/admin/workspaces/members" class="row" style="gap:10px;align-items:flex-end;margin-top:8px">
 <div style="flex:1"><label>Add someone already on the team (email)</label><input name=email type=email required></div>
 <button class="btn ghost">Add to this workspace</button></form>
<p class=muted>To bring in a new person (a client, say), switch to this workspace and invite them on
<a href="/admin/team">Team</a>; they join the workspace you are in and see only it.</p>""")
    body = f"""<h1>Workspaces</h1>{_flash(msg, error)}
<p class=muted>One workspace per client or brand. Each has its own connected accounts, destinations,
posts, media, schedules, plugs, comments inbox, API keys and webhooks. Platform app keys on Setup
are shared by all of them.</p>
<div class=card><table><tr><th>Workspace</th><th>Members</th><th></th></tr>{rows}</table></div>
{create_form}
<h2>People in this workspace</h2>
<div class=card><table><tr><th>Name</th><th>Email</th><th>Role</th><th></th></tr>{member_rows}</table>
{add_form}</div>"""
    return admin_page("Workspaces", body, "workspaces")


@router.post("/admin/workspaces/new")
def create_route(user=Depends(require_owner), name: str = Form(""), switch_now: str = Form("",
                 alias="switch")):
    try:
        org = create(user, name)
    except ValueError as exc:
        return RedirectResponse(f"/admin/workspaces?error={quote_plus(str(exc))}", 303)
    if switch_now:
        switch(user, org["id"])
        return RedirectResponse(f"/admin/pipeline/setup?msg=" + quote_plus(
            f"Now in {org['name']}. Connect this client's accounts below."), 303)
    return RedirectResponse("/admin/workspaces?msg=" + quote_plus(f"Created {org['name']}."), 303)


@router.post("/admin/workspaces/{org_id}/switch")
def switch_route(org_id: int, user=Depends(require_viewer)):
    switch(user, org_id)
    return RedirectResponse("/admin/pipeline", 303)


@router.post("/admin/workspaces/members")
def add_member_route(user=Depends(require_admin), email: str = Form("")):
    try:
        u = add_member(require_org(), email)
    except ValueError as exc:
        return RedirectResponse(f"/admin/workspaces?error={quote_plus(str(exc))}", 303)
    return RedirectResponse("/admin/workspaces?msg=" + quote_plus(f"Added {u['name'] or u['email']}."), 303)


@router.post("/admin/workspaces/members/{user_id}/remove")
def remove_member_route(user_id: int, user=Depends(require_admin)):
    try:
        remove_member(require_org(), user_id, user["id"])
    except ValueError as exc:
        return RedirectResponse(f"/admin/workspaces?error={quote_plus(str(exc))}", 303)
    return RedirectResponse("/admin/workspaces?msg=Removed.", 303)
