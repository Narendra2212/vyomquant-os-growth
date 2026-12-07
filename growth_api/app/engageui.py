"""Pages for engagement: the comments inbox, plugs, communities, and API keys & webhooks.

The work lives in social/inbox.py, social/plugs.py, social/communities.py, publicapi.py and
webhooks.py; this module only renders and routes. Every page reads the workspace through
`orgs.require_org()`, so nothing here can reach another client's data.

Secrets (an API key, a webhook signing secret) are rendered once, in the response to the POST
that made them, never put in a redirect URL where they would land in logs and history.
"""
from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import connectors
from .common import require_admin, require_editor, require_viewer
from .orgs import require_org
from .ui import admin_page, esc

router = APIRouter()


def _flash(msg: str = "", error: str = "") -> str:
    return ((f"<div class=flash>{esc(msg)}</div>" if msg else "")
            + (f"<div class=badbox>{esc(error)}</div>" if error else ""))


def _go(path: str, msg: str = "", error: str = "") -> RedirectResponse:
    qs = ("msg=" + quote_plus(msg)) if msg else ("error=" + quote_plus(error) if error else "")
    return RedirectResponse(path + ("?" + qs if qs else ""), 303)


def _when(v) -> str:
    return esc(str(v)[:16].replace("T", " ")) if v else "—"


# ------------------------------------------------------------------------------- inbox

@router.get("/admin/social/inbox", response_class=HTMLResponse)
def inbox_page(user=Depends(require_viewer), status: str = "", platform: str = "",
               msg: str = "", error: str = ""):
    from .social import engage, inbox
    org = require_org()
    rows = inbox.list_comments(org, status=status if status in ("new", "read", "replied",
                                                                  "archived") else "",
                               platform=platform, limit=100)
    c = inbox.counts(org)
    can_reply = user["role"] in ("owner", "admin", "editor")
    items = []
    for r in rows:
        reply_form = ""
        if can_reply and engage.can("reply", r["platform"]) and r["status"] != "replied":
            reply_form = (f'<form method=post action="/admin/social/inbox/{r["id"]}/reply" '
                          f'class=row style="gap:8px;margin-top:8px"><input name=text required '
                          f'maxlength=2000 placeholder="Reply as the account that posted" '
                          f'style="flex:1"><button>Reply</button></form>')
        replied = (f'<div class=muted style="margin-top:6px">↳ You replied: '
                   f'{esc(r["reply_text"])}</div>' if r["status"] == "replied" else "")
        actions = ""
        if can_reply:
            for st, lab in (("read", "Mark read"), ("archived", "Archive")):
                if r["status"] != st:
                    actions += (f'<form method=post action="/admin/social/inbox/{r["id"]}/status"'
                                f' style="display:inline"><input type=hidden name=status '
                                f'value={st}><button class="btn ghost">{lab}</button></form> ')
        link = (f' · <a href="{esc(r["post_url"])}" target=_blank rel=noopener>post</a>'
                if r.get("post_url") else "")
        items.append(f"""<div class=card><div class=muted><span class=pill>{esc(r['platform'])}</span>
 <span class=pill>{esc(r['status'])}</span> on <b>{esc(r['post_title'])}</b>
 ({esc(r.get('destination_name') or '')}){link} · {_when(r['posted_at'])}</div>
<p style="margin:8px 0"><b>{esc(r['author'] or r['author_handle'])}</b>
 <span class=muted>{esc(r['author_handle'])}</span><br>{esc(r['body'])}</p>
{replied}{reply_form}<div style="margin-top:6px">{actions}</div></div>""")
    tabs = " · ".join(
        (f"<b>{lab}</b>" if status == key else f'<a href="/admin/social/inbox?status={key}">{lab}</a>')
        for key, lab in (("", f"Open ({c['open']})"), ("new", f"New ({c['new']})"),
                         ("replied", "Replied"), ("archived", "Archived")))
    body = f"""<h1>Comments</h1>{_flash(msg, error)}
<p class=muted>Replies to what this workspace published in the last few weeks, read every half
hour from X, Bluesky, Mastodon, Reddit, Facebook, Instagram, Threads and YouTube. Replies go out
from the account that made the post and pass the same compliance check as posts.</p>
<p>{tabs}</p>{''.join(items) or '<div class=card class=muted>No comments yet. They appear here after the next read of your published posts.</div>'}"""
    return admin_page("Comments", body, "social")


@router.post("/admin/social/inbox/{comment_id}/reply")
def inbox_reply(comment_id: int, user=Depends(require_editor), text: str = Form("")):
    from .social import inbox
    try:
        inbox.reply(require_org(), comment_id, text, user["id"])
    except (connectors.ConnectorError, ValueError) as exc:
        return _go("/admin/social/inbox", error=f"Reply not sent: {exc}")
    return _go("/admin/social/inbox", msg="Reply sent.")


@router.post("/admin/social/inbox/{comment_id}/status")
def inbox_status(comment_id: int, user=Depends(require_editor), status: str = Form("read")):
    from .social import inbox
    try:
        inbox.set_status(require_org(), comment_id, status)
    except ValueError:
        return _go("/admin/social/inbox", error="Unknown status.")
    return _go("/admin/social/inbox")


# ------------------------------------------------------------------------------- plugs

@router.get("/admin/social/plugs", response_class=HTMLResponse)
def plugs_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    from . import social
    from .social import engage, plugs
    org = require_org()
    editor = user["role"] in ("owner", "admin", "editor")
    rows = "".join(
        f"<tr><td><b>{esc(p['name'])}</b><div class=muted>{esc(p['platform'] or 'any platform')}:"
        f" at {int(p['threshold'])} {esc(p['metric'])} within {int(p['within_days'])} days → "
        f"{esc(p['action'])}{' (auto-approve)' if p['auto_approve'] else ''}</div></td>"
        f"<td>{int(p['fired'])}</td><td>{'on' if p['enabled'] else 'off'}</td><td>"
        + ("" if not editor else
           f'<form method=post action="/admin/social/plugs/{p["id"]}/toggle" style="display:inline">'
           f'<button class="btn ghost">{"Pause" if p["enabled"] else "Resume"}</button></form> '
           f'<form method=post action="/admin/social/plugs/{p["id"]}/delete" style="display:inline">'
           f'<button class="btn ghost">Delete</button></form>')
        + "</td></tr>" for p in plugs.list_plugs(org))
    runs = "".join(
        f"<tr><td>{_when(r['created_at'])}</td><td>{esc(r['plug_name'])}</td>"
        f"<td>{esc(r['platform'])}</td><td>{int(r['value'] or 0)}</td>"
        f"<td><span class=pill>{esc(r['status'])}</span> {esc(r['detail'])}</td></tr>"
        for r in plugs.runs(org))
    platforms = sorted(set(engage.REPLIERS) | set(engage.REPOSTERS))
    popts = '<option value="">any platform</option>' + "".join(
        f"<option value={p}>{p}</option>" for p in platforms)
    dests = "".join(
        f'<label class=chk><input type=checkbox name=destination_ids value={d["id"]}> '
        f'{esc(d["platform"])} · {esc(d["destination_name"])}</label> '
        for d in social.list_destinations(org))
    owner_opt = ("" if user["role"] != "owner" else
                 '<label class=chk><input type=checkbox name=auto_approve value=1> crossposts '
                 'skip review (owner only)</label>')
    form = "" if not editor else f"""<h2>New plug</h2>
<form method=post action="/admin/social/plugs/new" class=card>
<div class=two><div><label>Name</label><input name=name maxlength=120 placeholder="Boost winners"></div>
<div><label>Platform</label><select name=platform>{popts}</select></div></div>
<div class=two style="margin-top:8px"><div><label>When a post reaches</label>
<div class=row style="gap:8px"><input name=threshold type=number min=1 value=50 style="width:110px">
<select name=metric><option>likes</option><option>reposts</option><option>comments</option>
<option>views</option><option>score</option></select></div></div>
<div><label>within (days of publishing)</label><input name=within_days type=number min=1 max=60 value=7></div></div>
<label style="display:block;margin-top:8px">Then</label><select name=action>
<option value=reply>reply under it</option><option value=repost>repost / boost it</option>
<option value=crosspost>post it again to other destinations</option></select>
<label style="display:block;margin-top:8px">Reply text (for "reply")</label>
<textarea name=reply_text rows=2 maxlength=2000 placeholder="Thanks for the interest! Full breakdown here: …"></textarea>
<label style="display:block;margin-top:8px">Destinations (for "post it again")</label><div>{dests or '<span class=muted>none yet</span>'}</div>
{owner_opt}<button style="margin-top:10px">Create plug</button></form>"""
    body = f"""<h1>Plugs</h1>{_flash(msg, error)}
<p class=muted>Act automatically when a post takes off. Plugs read the metrics the analytics
sync already collects, fire at most once per post, and a crosspost waits in Review unless the
owner lets it skip. Reposting works on X, Bluesky, Mastodon and Threads.</p>
<div class=card><table><tr><th>Plug</th><th>Fired</th><th>State</th><th></th></tr>
{rows or '<tr><td colspan=4 class=muted>No plugs yet.</td></tr>'}</table></div>
{form}<h2>Recent runs</h2><div class=card><table><tr><th>When</th><th>Plug</th><th>Platform</th>
<th>Value</th><th>Result</th></tr>{runs or '<tr><td colspan=5 class=muted>Nothing has fired yet.</td></tr>'}</table></div>"""
    return admin_page("Plugs", body, "social")


@router.post("/admin/social/plugs/new")
async def plugs_create(request: Request, user=Depends(require_editor)):
    from .social import plugs
    f = await request.form()
    try:
        plugs.create(require_org(), user, name=str(f.get("name") or ""),
                     platform=str(f.get("platform") or ""), metric=str(f.get("metric") or ""),
                     threshold=int(f.get("threshold") or 0), action=str(f.get("action") or ""),
                     reply_text=str(f.get("reply_text") or ""),
                     destination_ids=[int(x) for x in f.getlist("destination_ids")],
                     auto_approve=bool(f.get("auto_approve")),
                     within_days=int(f.get("within_days") or 7))
    except ValueError as exc:
        return _go("/admin/social/plugs", error=str(exc))
    return _go("/admin/social/plugs", msg="Plug created. It checks posts every few minutes.")


@router.post("/admin/social/plugs/{plug_id}/toggle")
def plugs_toggle(plug_id: int, user=Depends(require_editor)):
    from .db import one
    from .social import plugs
    org = require_org()
    p = one("SELECT enabled FROM social_plugs WHERE id = %s AND org_id = %s", (plug_id, org))
    if p:
        plugs.set_enabled(org, plug_id, not p["enabled"])
    return _go("/admin/social/plugs")


@router.post("/admin/social/plugs/{plug_id}/delete")
def plugs_delete(plug_id: int, user=Depends(require_editor)):
    from .social import plugs
    plugs.delete(require_org(), plug_id)
    return _go("/admin/social/plugs", msg="Plug deleted.")


# ------------------------------------------------------------------------- communities

def _community_table(platform: str, found: list[dict], have: set[str]) -> str:
    rows = []
    for c in found:
        taken = c["identifier"].lower() in have
        box = ("<span class=muted>added</span>" if taken else
               f'<input type=checkbox name=chosen value="{esc(c["identifier"])}|{esc(c["name"])}">')
        extra = f"{int(c['members']):,} members" if c.get("members") else ""
        rows.append(f"<tr><td>{box}</td><td><b>{esc(c['name'])}</b>"
                    f"{' <span class=pill>NSFW</span>' if c.get('nsfw') else ''}"
                    f"<div class=muted>{esc(c.get('detail') or '')}</div></td>"
                    f"<td class=muted>{extra}</td></tr>")
    return (f'<form method=post action="/admin/social/communities/add">'
            f'<input type=hidden name=platform value={platform}>'
            f'<table><tr><th></th><th>Community</th><th></th></tr>{"".join(rows)}</table>'
            f'<label class=chk><input type=checkbox name=confirm value=1> I have read these '
            f"communities' rules and may post there</label> "
            f'<button style="margin-top:8px">Add selected as destinations</button></form>')


@router.get("/admin/social/communities", response_class=HTMLResponse)
def communities_page(user=Depends(require_editor), load: str = "", msg: str = "",
                     error: str = ""):
    from .social import communities, reddit
    org = require_org()
    reddit_html = ('<a class="btn ghost" href="/admin/social/communities?load=reddit#reddit">'
                   'Load my subreddits</a>')
    discord_html = ('<a class="btn ghost" href="/admin/social/communities?load=discord#discord">'
                    'Load my Discord channels</a>')
    if load == "reddit":
        try:
            found = communities.reddit_joined(org)
            reddit_html = (_community_table("reddit", found, communities.existing(org, "reddit"))
                           if found else "<p class=muted>The connected account has not joined "
                           "any subreddits.</p>")
        except connectors.ConnectorError as exc:
            reddit_html = f"<div class=badbox>{esc(exc)}</div>"
    if load == "discord":
        parts = []
        try:
            parts.append(f'<p>Not in a server yet? Send its admins this link to add the bot: '
                         f'<a href="{esc(communities.discord_invite_url())}" target=_blank '
                         f'rel=noopener>bot invite link</a></p>')
            found = communities.discord_channels()
            parts.append(_community_table("discord", found, communities.existing(org, "discord"))
                         if found else "<p class=muted>The bot is not in any server yet.</p>")
        except connectors.ConnectorError as exc:
            parts.append(f"<div class=badbox>{esc(exc)}</div>")
        discord_html = "".join(parts)
    body = f"""<h1>Communities</h1>{_flash(msg, error)}
<p class=muted>Find the communities you belong to and pick the ones to post in. Each becomes a
destination with its own rules. There is deliberately no "post everywhere" button: Reddit
suspends accounts that post the same thing to many subreddits, so a post goes to at most
{reddit.max_subreddits_per_post()} subreddits a day, and Discord bans automated personal
accounts, so servers are reached through a bot their admins add.</p>
<h2 id=reddit>Reddit: subreddits you have joined</h2><div class=card>{reddit_html}</div>
<h2 id=discord>Discord: channels the bot can post in</h2><div class=card>{discord_html}</div>
<h2 id=x>X Communities</h2><div class=card>
<p class=muted>X's API does not list the communities you are in, so paste their links, one per line.</p>
<form method=post action="/admin/social/communities/x">
<textarea name=links rows=4 placeholder="https://x.com/i/communities/1234567890123456789"></textarea>
<label class=chk><input type=checkbox name=confirm value=1> I have read these communities' rules and may post there</label>
<button style="margin-top:8px">Add these communities</button></form></div>"""
    return admin_page("Communities", body, "social")


def _confirm_allowed(user, confirm: str) -> bool:
    from . import publishing
    return bool(confirm) and publishing.is_reviewer(user)


@router.post("/admin/social/communities/add", response_class=HTMLResponse)
async def communities_add(request: Request, user=Depends(require_editor)):
    from .social import communities
    f = await request.form()
    platform = str(f.get("platform") or "")
    chosen = []
    for v in f.getlist("chosen"):
        ident, _, name = str(v).partition("|")
        if ident:
            chosen.append((ident, name or ident))
    if not chosen:
        return _go("/admin/social/communities", error="Tick at least one community.")
    try:
        lines = communities.add(require_org(), user, platform, chosen,
                                confirm=_confirm_allowed(user, str(f.get("confirm") or "")))
    except ValueError as exc:
        return _go("/admin/social/communities", error=str(exc))
    return _go("/admin/social/communities", msg=" · ".join(lines)[:1500])


@router.post("/admin/social/communities/x")
def communities_x(user=Depends(require_editor), links: str = Form(""), confirm: str = Form("")):
    from .social import communities
    found = communities.x_communities_from_text(links)
    if not found:
        return _go("/admin/social/communities", error="No X Community links found.")
    lines = communities.add(require_org(), user, "x",
                            [(c["identifier"], c["name"]) for c in found],
                            confirm=_confirm_allowed(user, confirm))
    return _go("/admin/social/communities", msg=" · ".join(lines)[:1500])


# --------------------------------------------------------------------- API & webhooks

def _developers(user, org: int, *, msg: str = "", error: str = "", reveal: str = "") -> str:
    from . import publicapi, webhooks
    keys = "".join(
        f"<tr><td><b>{esc(k['name'])}</b><div class=muted><code>{esc(k['prefix'])}…</code> · "
        f"{esc(', '.join(k['scopes']))} · by {esc(k.get('created_by_name') or '?')}</div></td>"
        f"<td>{_when(k['last_used_at'])}</td><td>"
        + ("<span class=pill>revoked</span>" if k["revoked_at"] else
           f'<form method=post action="/admin/developers/keys/{k["id"]}/revoke">'
           f'<button class="btn ghost">Revoke</button></form>')
        + "</td></tr>" for k in publicapi.list_keys(org))
    eps = "".join(
        f"<tr><td><code>{esc(e['url'])}</code><div class=muted>"
        f"{esc(', '.join(e['events']) or 'all events')}</div></td><td>"
        f'<form method=post action="/admin/developers/webhooks/{e["id"]}/test" style="display:inline">'
        f'<button class="btn ghost">Send test</button></form> '
        f'<form method=post action="/admin/developers/webhooks/{e["id"]}/delete" style="display:inline">'
        f'<button class="btn ghost">Delete</button></form></td></tr>'
        for e in webhooks.endpoints(org))
    dels = "".join(
        f"<tr><td>{_when(d['created_at'])}</td><td>{esc(d['event'])}</td>"
        f"<td class=muted>{esc(d['url'])}</td><td><span class=pill>{esc(d['status'])}</span> "
        f"{esc(d['response_code'] or '')} {esc((d['last_error'] or '')[:120])}</td></tr>"
        for d in webhooks.recent_deliveries(org))
    scope_boxes = "".join(
        f'<label class=chk><input type=checkbox name=scopes value={s}{" checked" if s == "read" else ""}>'
        f" {s}</label> " for s in publicapi.SCOPES)
    event_boxes = "".join(
        f'<label class=chk><input type=checkbox name=events value="{e}"> {e}</label> '
        for e in webhooks.EVENTS if e != "webhook.test")
    reveal_html = (f'<div class=card style="border:2px solid var(--accent)"><b>Copy this now — it '
                   f'is shown only once.</b><pre style="white-space:pre-wrap;user-select:all">'
                   f'{esc(reveal)}</pre></div>' if reveal else "")
    return f"""<h1>API &amp; webhooks</h1>{_flash(msg, error)}{reveal_html}
<p class=muted>Let other tools post through this workspace and hear what happens. Everything is
scoped to the workspace you are in. Reference: <code>GET /api/v1/me</code>,
<code>/destinations</code>, <code>/posts</code>, <code>POST /posts</code>, <code>/media</code>,
<code>/comments</code>, <code>POST /comments/{{id}}/reply</code>, with
<code>Authorization: Bearer vq_…</code>. Full reference: <code>docs/engagement-api-workspaces.md</code>.</p>
<h2>API keys</h2><div class=card><table><tr><th>Key</th><th>Last used</th><th></th></tr>
{keys or '<tr><td colspan=3 class=muted>No keys yet.</td></tr>'}</table>
<form method=post action="/admin/developers/keys" class=row style="gap:10px;align-items:flex-end;margin-top:10px">
<div style="flex:1"><label>Name</label><input name=name maxlength=80 placeholder="Zapier" required></div>
<div>{scope_boxes}</div><button>Create key</button></form>
<p class=muted>read: list things · write: create posts that wait for review, upload media, reply ·
publish: also approve and schedule, as you.</p></div>
<h2>Webhooks</h2><div class=card><table><tr><th>Endpoint</th><th></th></tr>
{eps or '<tr><td colspan=2 class=muted>No endpoints yet.</td></tr>'}</table>
<form method=post action="/admin/developers/webhooks" style="margin-top:10px">
<label>HTTPS URL</label><input name=url type=url required placeholder="https://example.com/hooks/vyomquant">
<div style="margin-top:6px">{event_boxes} <span class=muted>(none ticked = all)</span></div>
<button style="margin-top:8px">Add endpoint</button></form>
<p class=muted>Each request carries <code>X-VQ-Event</code> and <code>X-VQ-Signature: t=…,v1=…</code>,
an HMAC-SHA256 of <code>t + "." + body</code> with the endpoint's secret. Failed deliveries retry
with backoff, up to 8 times.</p></div>
<h2>Recent deliveries</h2><div class=card><table><tr><th>When</th><th>Event</th><th>Endpoint</th><th>Result</th></tr>
{dels or '<tr><td colspan=4 class=muted>Nothing sent yet.</td></tr>'}</table></div>"""


@router.get("/admin/developers", response_class=HTMLResponse)
def developers_page(user=Depends(require_admin), msg: str = "", error: str = ""):
    return admin_page("API & webhooks", _developers(user, require_org(), msg=msg, error=error),
                      "social")


@router.post("/admin/developers/keys", response_class=HTMLResponse)
async def developers_key(request: Request, user=Depends(require_admin)):
    from . import publicapi
    f = await request.form()
    org = require_org()
    _row, key = publicapi.create_key(org, user, str(f.get("name") or ""),
                                     [str(s) for s in f.getlist("scopes")])
    return admin_page("API & webhooks", _developers(user, org, msg="Key created.", reveal=key),
                      "social")


@router.post("/admin/developers/keys/{key_id}/revoke")
def developers_revoke(key_id: int, user=Depends(require_admin)):
    from . import publicapi
    publicapi.revoke_key(require_org(), key_id)
    return _go("/admin/developers", msg="Key revoked.")


@router.post("/admin/developers/webhooks", response_class=HTMLResponse)
async def developers_webhook(request: Request, user=Depends(require_admin)):
    from . import crypto, webhooks
    f = await request.form()
    org = require_org()
    try:
        _row, secret = webhooks.create_endpoint(org, str(f.get("url") or ""),
                                                [str(e) for e in f.getlist("events")], user)
    except (ValueError, crypto.CryptoUnavailable) as exc:
        return _go("/admin/developers", error=str(exc))
    return admin_page("API & webhooks",
                      _developers(user, org, msg="Endpoint added. Its signing secret:",
                                  reveal=secret), "social")


@router.post("/admin/developers/webhooks/{endpoint_id}/delete")
def developers_webhook_delete(endpoint_id: int, user=Depends(require_admin)):
    from . import webhooks
    webhooks.delete_endpoint(require_org(), endpoint_id)
    return _go("/admin/developers", msg="Endpoint deleted.")


@router.post("/admin/developers/webhooks/{endpoint_id}/test")
def developers_webhook_test(endpoint_id: int, user=Depends(require_admin)):
    import json
    import time
    from datetime import datetime, timezone

    from . import jobs
    from .db import one
    org = require_org()
    ep = one("SELECT id FROM webhook_endpoints WHERE id = %s AND org_id = %s",
             (endpoint_id, org))
    if ep is None:
        return _go("/admin/developers", error="No such endpoint.")
    body = {"event": "webhook.test", "created_at": datetime.now(timezone.utc).isoformat(),
            "data": {"message": "Test from VyomQuant Growth."}}
    row = one("""INSERT INTO webhook_deliveries (org_id, endpoint_id, event, event_key, payload)
                 VALUES (%s,%s,'webhook.test',%s,%s) RETURNING id""",
              (org, ep["id"], f"webhook.test:{time.time_ns()}", json.dumps(body)))
    jobs.enqueue("webhook_deliver", {"delivery_id": row["id"]}, org_id=org,
                 idempotency_key=f"webhook:{row['id']}", max_attempts=1)
    return _go("/admin/developers", msg="Test queued; it appears under Recent deliveries "
               "within a minute.")
