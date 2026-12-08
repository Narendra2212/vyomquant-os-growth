"""Postiz: channels and communities (Setup -> Postiz).

Growth OS writes, checks and approves content; Postiz posts it. This page shows what the
connected Postiz has, imports its channels as destinations, and turns a channel into as many
community destinations as wanted -- a subreddit, a Discord or Slack channel, a Lemmy or Farcaster
community, a Skool or MeWe group, a Whop forum, a Pinterest board, an X Community -- picked
from the live lists Postiz reads from each platform.
"""
from __future__ import annotations

import logging
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import social
from .auth import audit
from .common import require_admin, require_viewer
from .db import q
from .orgs import require_org
from .social import postiz
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter()


def _flash(msg: str, error: str) -> str:
    return ((f'<div class=flash>{esc(msg)}</div>' if msg else "")
            + (f'<div class=badbox>{esc(error)}</div>' if error else ""))


def _back(msg: str = "", error: str = "", anchor: str = "") -> RedirectResponse:
    query = f"msg={quote_plus(msg[:400])}" if msg else f"error={quote_plus(error[:400])}"
    return RedirectResponse(f"/admin/postiz?{query}{anchor}", status_code=303)


def _postiz_web_url() -> str:
    base = postiz.api_url()
    return base[:-4] if base.endswith("/api") else base


def _community_rows(org_id: int, channel_id: str) -> str:
    rows = q("""SELECT id, destination_name, status, promotional_allowed, metadata
                  FROM social_destinations
                 WHERE org_id = %s AND metadata->>'via' = 'postiz'
                   AND metadata->>'postiz_id' = %s AND metadata ? 'community'
                   AND status <> 'disabled'
              ORDER BY destination_name""", (org_id, str(channel_id)))
    return "".join(
        f"<tr><td>{esc(r['metadata'].get('community') or r['destination_name'])}</td>"
        f"<td><span class=pill>{esc(r['status'])}</span></td>"
        f"<td>{'yes' if r['promotional_allowed'] else 'no (held for promotional posts)'}</td>"
        f"<td><form method=post action='/admin/postiz/community/{r['id']}/remove' "
        f"style='display:inline'><button class=ghost>Remove</button></form></td></tr>"
        for r in rows)


def _picker(channel: dict, word: str, parent: str, parent_name: str, is_admin: bool) -> str:
    """The add-a-community form for one channel."""
    ident = str(channel.get("identifier") or "")
    spec = postiz.COMMUNITIES.get(ident)
    cid = str(channel.get("id"))
    if spec is None or not is_admin:
        return ""
    promo = ('<label class=chk><input type=checkbox name=promotional_allowed value=1> This '
             "community's rules allow posts about VyomQuant</label>")
    if spec.get("manual"):
        return f"""<form method=post action="/admin/postiz/community" class=row style="gap:6px">
<input type=hidden name=channel_id value="{esc(cid)}">
<input name=community_id placeholder="https://x.com/i/communities/1234567890" style="min-width:340px">
<input type=hidden name=community_name value="">{promo}
<button>Add {esc(spec['label'].lower())}</button></form>"""
    search = ""
    if spec.get("search"):
        search = f"""<form method=get action="/admin/postiz" class=row style="gap:6px">
<input type=hidden name=channel value="{esc(cid)}">
<input name=word value="{esc(word)}" placeholder="Search {esc(spec['label'].lower())}s">
<button class=ghost>Search</button></form>"""
    options: list[dict] = []
    error = ""
    second = spec.get("second")
    wants_list = bool(spec.get("list")) or bool(word.strip())
    try:
        if parent and second:
            options = postiz.community_options(cid, ident, parent=parent)
        elif wants_list:
            options = postiz.community_options(cid, ident, word=word)
    except Exception as exc:  # noqa: BLE001 - shown, never raised
        error = f"Postiz could not list them: {exc}"
    if error:
        return search + f"<p class=muted>{esc(error)}</p>"
    if not options:
        return search + ("<p class=muted>Nothing found.</p>" if word.strip() else "")
    if second and not parent:
        # First choose the group/company, then its label/forum.
        items = "".join(
            f"<li>{esc(o['name'])} <a href='/admin/postiz?channel={quote_plus(cid)}"
            f"&parent={quote_plus(o['id'])}&parent_name={quote_plus(o['name'])}'>choose →</a></li>"
            for o in options[:50])
        return f"<p>Choose a {esc(spec['label'].lower())}:</p><ul>{items}</ul>"
    choices = "".join(f'<option value="{esc(o["id"])}|{esc(o["name"])}">{esc(o["name"])}</option>'
                      for o in options[:200])
    hidden = (f'<input type=hidden name=parent value="{esc(parent)}">'
              f'<input type=hidden name=parent_name value="{esc(parent_name)}">' if parent else "")
    label = second[1] if (parent and second) else spec["label"]
    return f"""{search}<form method=post action="/admin/postiz/community" class=row style="gap:6px">
<input type=hidden name=channel_id value="{esc(cid)}">{hidden}
<select name=choice>{choices}</select>{promo}
<button>Add {esc(label.lower())}</button></form>"""


@router.get("/admin/postiz", response_class=HTMLResponse)
def postiz_page(user=Depends(require_viewer), msg: str = "", error: str = "", channel: str = "",
                word: str = "", parent: str = "", parent_name: str = ""):
    org_id = require_org()
    is_admin = user["role"] in ("owner", "admin")
    if not postiz.api_key():
        body = f"""{_flash(msg, error)}
<div class=card><h3>Connect Postiz</h3>
<p>Postiz posts everything Growth OS approves. Open your Postiz, go to Settings → Public API and
copy the key, then paste it with the Postiz URL on
<a href="/admin/pipeline/setup#sec-postiz">1 · Setup → Postiz</a>
(for the self-hosted Postiz the URL is <code>https://postiz.vyomquant.in/api</code>).</p></div>"""
        return HTMLResponse(admin_page("Postiz", body, "social"))

    channels = postiz.integrations(refresh=True)
    web = _postiz_web_url()
    route_all = postiz.route_all()
    cards = []
    for c in channels:
        ident = str(c.get("identifier") or "")
        cid = str(c.get("id"))
        platform = postiz.PLATFORM_OF.get(ident)
        spec = postiz.COMMUNITIES.get(ident)
        community = ""
        if spec is not None:
            rows = _community_rows(org_id, cid)
            open_attr = " open" if channel == cid else ""
            community = f"""<details{open_attr}><summary>{esc(spec['label'])}s
({'add one to post there' if not rows else 'posting to the ones below'})</summary>
{f"<table><tr><th>{esc(spec['label'])}</th><th>Status</th><th>Promotion allowed</th><th></th></tr>{rows}</table>" if rows else ""}
{_picker(c, word if channel == cid else "", parent if channel == cid else "",
         parent_name if channel == cid else "", is_admin)}</details>"""
        cards.append(
            f"<div class=card><b>{esc(str(c.get('name') or cid))}</b> "
            f"<code>{esc(ident)}</code> "
            + (f"<span class=pill>posts as {esc(platform)}</span> " if platform else
               "<span class=pill>not used by Growth OS</span> ")
            + ("<span class='pill ok'>connected</span>" if postiz._usable(c) else
               "<span class='pill bad'>reconnect in Postiz</span>")
            + community + "</div>")
    switch = ("<span class='pill ok'>on</span> every approved post goes through Postiz when "
              "Postiz has a channel for its platform" if route_all else
              "<span class=pill>off</span> only imported Postiz channels and platforms without "
              "their own keys go through Postiz")
    import_btn = ('<form method=post action="/admin/pipeline/postiz/import" style="display:inline">'
                  '<button>Import channels from Postiz</button></form>' if is_admin else "")
    body = f"""{_flash(msg, error)}
<div class=card><h3>Postiz posts, Growth OS writes</h3>
<p>Content is generated, compliance-checked and approved here; approved posts are handed to
<a href="{esc(web)}" target=_blank rel=noopener>your Postiz</a>, which publishes them. Connect a
new account inside Postiz (Add channel), then import it here.</p>
<p>Send everything through Postiz: {switch}. Change it on
<a href="/admin/pipeline/setup#sec-postiz">1 · Setup → Postiz</a>.</p>
{import_btn} <a class=btn href="{esc(web)}/launches" target=_blank rel=noopener>Open Postiz →</a>
</div>
<h2>Channels in Postiz <span class=muted>({len(channels)})</span></h2>
<p class=muted>For channels that have them, add the communities to post in. Each one becomes its
own destination: the AI writes a separate post for it, so the same text is never sprayed across
communities, and a public community gets one post a day at most.</p>
{"".join(cards) or f'<div class=card muted>No channels yet. {esc(postiz.last_error() or "Add your accounts in Postiz with Add channel.")}</div>'}"""
    return HTMLResponse(admin_page("Postiz", body, "social"))


@router.post("/admin/postiz/community")
async def postiz_add_community(request: Request, user=Depends(require_admin)):
    org_id = require_org()
    form = await request.form()
    channel_id = str(form.get("channel_id") or "")
    choice = str(form.get("choice") or "")
    community_id, _, community_name = choice.partition("|")
    if not choice:
        community_id = str(form.get("community_id") or "").strip()
        community_name = str(form.get("community_name") or "") or community_id
    parent = str(form.get("parent") or "")
    try:
        if parent:
            # Two-level communities: the first choice is the group/company, this is the
            # label/forum inside it.
            dest = postiz.add_community(
                org_id, user, channel_id, community_id=parent,
                community_name=str(form.get("parent_name") or parent),
                second_id=community_id, second_name=community_name,
                promotional_allowed=bool(form.get("promotional_allowed")))
        else:
            dest = postiz.add_community(
                org_id, user, channel_id, community_id=community_id,
                community_name=community_name,
                promotional_allowed=bool(form.get("promotional_allowed")))
    except Exception as exc:  # noqa: BLE001 - shown to the operator
        return _back(error=str(exc))
    social.register()
    audit("postiz_community_added", f"destination #{dest['id']}", dest["destination_name"][:200])
    return _back(msg=f"Added {dest['destination_name']}.")


@router.post("/admin/postiz/community/{destination_id}/remove")
def postiz_remove_community(destination_id: int, user=Depends(require_admin)):
    org_id = require_org()
    q("""UPDATE social_destinations SET status = 'disabled', updated_at = now()
          WHERE id = %s AND org_id = %s AND metadata->>'via' = 'postiz'
            AND metadata ? 'community'""", (destination_id, org_id))
    audit("postiz_community_removed", f"destination #{destination_id}", "")
    return _back(msg="Removed. Nothing more will be posted there.")
