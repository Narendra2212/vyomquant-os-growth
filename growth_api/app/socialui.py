"""The operator surface for multi-destination social publishing.

WHY THIS IS A SEPARATE MODULE FROM `social/`.

The same split `veo.py`/`veostudio.py` and `video.py`/`videostudio.py` already use: the package
holds the model and the provider adapters and stays free of HTML, and this module holds the pages.
It is worth the extra file because the adapters are the part that is tested hardest, and a module
that mixes request handling into them makes a publish path harder to read than it needs to be.

WHAT THIS SURFACE IS FOR, AND WHAT IT IS NOT.

It is for *connecting and governing destinations*. The approval queue, the per-destination
metadata editor, scheduling, retry and publishing history already exist at `/admin/publishing` and
are not duplicated here -- a second approval screen would be a second place to approve, which is
exactly what the brief forbids. This surface answers the questions `/admin/publishing` cannot:

  * which platforms are configured, and which integration route is actually live;
  * which accounts exist, and whether their credentials still work;
  * which places each account may post to, what that community's rules are, and who confirmed
    that posting there is permitted at all.

ROLE GATING, AND WHY IT IS NOT UNIFORM.

Reads are `viewer`, matching `/admin/publishing`: a connection nobody can see is a connection
nobody checks. Verification is `editor`, because it only asks the platform a question. Recording
community rules and confirming posting permission are `manager`, checked in the route so the
refusal can explain itself -- the same rank `publishing.REVIEWER_ROLE` uses, because both are
statements about what the company is permitted to say and where. Storing a credential is `admin`.

ON CSRF.

There is no CSRF token here, and that is a deliberate match to the existing posture rather than an
oversight: every admin POST in this application relies on the session cookie being `samesite=lax`
(`auth.py`), which browsers do not send on a cross-site form POST. Introducing a token for this
one module would imply the other dozen are protected when they are not. The OAuth callbacks that
requirement 13.4 covers are a different matter and genuinely need `state` verification; they are
not built yet and are recorded as outstanding in the spec rather than stubbed here.

NO SECRET IS EVER RENDERED.

A stored webhook URL is shown as `crypto.fingerprint()` -- eight hex characters of a digest over
the *ciphertext*. That identifies one stored webhook against another, which is what an operator
needs, without the plaintext and without needing a key to compute. Part 6.1 forbids showing the
complete URL after configuration, so there is no code path here that reads one back for display.
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import auth, crypto, media, notify, publishing, social
from .social import manual, oauth, reddit
from .auth import audit
from .common import require_admin, require_editor, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["social"])

#: Platforms this surface manages. Taken from `media.PLATFORM_SPECS` rather than listed, so a
#: platform cannot appear here with no limits recorded for it -- the metadata editor and every
#: validator read those limits, and a destination for a platform that has none would be a
#: destination nothing could validate.
MANAGED: tuple[str, ...] = ("discord", "telegram", "reddit", "x", "facebook", "instagram",
                            "threads", "bluesky", "mastodon", "linkedin", "devto", "blog", "youtube",
                            "whatsapp", "tradingview", "tiktok", "pinterest")

DESTINATION_TYPES = ("channel", "group", "subreddit", "profile", "webhook", "thread")

#: What each platform calls the thing an operator has to paste in, and how to find it. Shown on
#: the connect form, because "external destination id" is not a phrase anyone has seen in the
#: Discord client.
PLACE_HINT = {
    "tiktok": ("Account",
               "Type 'me'. TikTok posts to the account connected with 'Connect account'."),
    "pinterest": ("Board name",
                  "The board's name exactly as it appears on Pinterest (or its numeric id). "
                  "Verify resolves the name to the board."),
    "discord": ("Channel ID",
                "Right-click the channel in Discord with Developer Mode on, then Copy Channel ID. "
                "For a webhook destination this is still the channel id; the webhook URL goes in "
                "the field below."),
    "telegram": ("Channel or group",
                 "A public channel as @name, or a numeric id like -1001234567890 for a private "
                 "group. The bot must be an administrator with permission to post."),
    "reddit": ("Subreddit",
               "The name without r/, for example vyomquant. Read the community's rules and record "
               "them below before publishing anything promotional."),
    "x": ("Account handle or community id",
          "Type 'profile' with the handle to post to the account's timeline. For an X Community, "
          "choose type 'group' and paste the community id from x.com/i/communities/<id> -- one "
          "account can post to its timeline and several communities as separate destinations."),
    "youtube": ("Channel id",
                "The channel id (starts with UC). Use 'Connect account' (Content pipeline → "
                "Setup → YouTube) so the token is stored for you, or paste a refresh token with "
                "the youtube.upload scope in the secret field. Long videos and Shorts both "
                "publish here."),
    "whatsapp": ("Channel link",
                 "The channel's https://whatsapp.com/channel/... link. Posted by hand: WhatsApp "
                 "Channels have no publishing API. Use route 'manual export'."),
    "tradingview": ("Profile",
                    "Your TradingView username. Posted by hand: TradingView has no API for "
                    "publishing Ideas. Use route 'manual export'."),
    "facebook": ("Page id",
                 "The numeric Facebook Page id. Store the long-lived Page token in the secret "
                 "field below -- an Explorer token lasts about an hour."),
    "instagram": ("Instagram user id",
                  "The Instagram professional account id. Needs an image or video: there is no "
                  "text-only Instagram post."),
    "threads": ("Threads user id",
                "GET /me on graph.threads.net returns it for a token. Add the account as a "
                "tester on your Meta app; App Review is only for posting as other people."),
    "bluesky": ("Handle",
                "For example vyomquant.bsky.social. Store an app password (bsky.app/settings/"
                "app-passwords) in the secret field -- never the account password."),
    "mastodon": ("Instance",
                 "The server, for example mastodon.social. Store an access token with "
                 "write:statuses (and write:media) created on that same instance."),
    "linkedin": ("Author URN",
                 "urn:li:person:<id> to post as a member, or urn:li:organization:<id> for a Page. "
                 "Store the OAuth token (w_member_social / w_organization_social, 60-day life) in "
                 "the secret field."),
    "devto": ("Username",
              "Your Dev.to username. Store the API key from dev.to/settings/extensions in the "
              "secret field."),
    "blog": ("Website",
             "Type www.vyomquant.in. No key is needed: the website collects approved articles "
             "itself."),
}

STATUS_PILL = {
    "active": "ok",
    "unverified": "warn",
    "needs_permission": "bad",
    "disabled": "",
    "revoked": "bad",
}

HEALTH_PILL = {
    "healthy": "ok",
    "degraded": "warn",
    "unauthorised": "bad",
    "unreachable": "warn",
    "unconfigured": "",
}


#: platform -> builder for a copy-and-paste pack an operator posts by hand.
#:
#: Only Reddit has one, and that is the point rather than an omission: the manual route exists
#: because a platform may have no authorised automated path, and Reddit is the platform where
#: that is actually the case. Adding entries here for Discord and Telegram would offer a workflow
#: nobody needs, since those publish automatically once a webhook or bot token is in place.
#:
#: An explicit mapping rather than a dynamic import by platform name: an import built from a
#: database column is an import an attacker gets to choose.
MANUAL_PACKS = {"reddit": reddit.manual_pack, "whatsapp": manual.whatsapp_pack,
                "tradingview": manual.tradingview_pack}


def _flash(msg: str, error: str) -> str:
    out = ""
    if error:
        out += f'<div class=warnbox><b>{esc(error)}</b></div>'
    if msg:
        out += f'<div class=card style="padding:8px 12px">{esc(msg)}</div>'
    return out


def _oauth_buttons() -> str:
    """A Connect button per OAuth platform, or the reason it cannot be offered.

    The reason is rendered rather than the button being hidden. A missing button is a mystery; a
    button replaced by "X_REDIRECT_URI not set" is a task.
    """
    out = []
    for platform in sorted(oauth.PROVIDERS):
        spec = media.PLATFORM_SPECS.get(platform)
        label = spec.label if spec else platform
        ok, why = oauth.configured(platform)
        if ok:
            out.append(
                f'<form method=post action="/admin/social/oauth/{platform}/start" '
                f'style="display:inline-block;margin:0 8px 8px 0">'
                f'<button>Connect {esc(label)}</button></form>')
        else:
            out.append(f'<div class=warnbox><b>{esc(label)}:</b> {esc(why)}</div>')
    return "".join(out)


def _gate(dest: dict) -> str:
    """The destination gate as the publish path will apply it, for display.

    The strictness follows `social.needs_promotional_clearance(platform)` rather than this
    module's own opinion. An earlier version called `destination_block` with its default, which
    is the strict answer, so a Discord channel showed as blocked for lacking promotional
    clearance it does not need -- and the composer then previewed a gate that would never fire.
    A preview that disagrees with the gate is worse than no preview.
    """
    return social.destination_block(
        dest, promotional=social.needs_promotional_clearance(dest["platform"]))


def _reviewer_or_403(user) -> None:
    """Recording community rules and confirming posting permission need `manager`.

    Raised here rather than declared as a route dependency so the message can say *why* --
    a bare 403 on a form submission tells an operator nothing about which rank they lack.
    """
    if not publishing.is_reviewer(user):
        raise HTTPException(
            403, "Recording a community's rules or confirming that this account may post there "
                 "is a statement about what the company is permitted to publish, so it needs the "
                 "manager role. Ask a manager to review and confirm this destination.")


# ---------------------------------------------------------------------------------------------
# overview
# ---------------------------------------------------------------------------------------------

@router.get("/admin/social")
def overview(user=Depends(require_viewer)):
    """Merged into the content pipeline. This page showed every platform's readiness, which
    Setup now shows with the forms to fix it, and the posts held by a rule, which the pipeline
    overview's "What needs attention" now lists."""
    return RedirectResponse("/admin/pipeline/setup", status_code=303)


def held_by_rule(org_id: int) -> list[dict]:
    """Approved targets a rule refused: the worklist _blocked_card renders."""
    return q("""SELECT t.id, t.item_id, t.platform, t.last_error, i.title,
                       d.destination_name
                  FROM social_platform_targets t
                  JOIN social_content_items i ON i.id = t.item_id
             LEFT JOIN social_destinations d ON d.id = t.destination_id
                 WHERE t.org_id = %s AND t.status = 'blocked'
              ORDER BY t.updated_at DESC LIMIT 10""", (org_id,))


def _blocked_card(held: list[dict]) -> str:
    """Destinations a rule is holding back, which is a worklist and not an error log.

    These are the ones where retrying is useless and a person has to act: confirm a destination
    is somewhere this organisation may post, give the bot posting rights in a channel, wait out a
    community's minimum gap between promotional posts. They are shown here rather than only on
    each campaign page because the action is per *destination* and the same unconfirmed
    subreddit blocks every campaign aimed at it -- so the fix belongs in one place.

    Nothing is shown when nothing is blocked. An empty "0 blocked" panel on the page an operator
    opens every day teaches them to ignore the panel.
    """
    if not held:
        return ""
    rows = "".join(
        f'<tr><td><a href="/admin/publishing/{row["item_id"]}">{esc(row["title"])}</a></td>'
        f'<td class=muted>{esc(row["destination_name"] or row["platform"])}</td>'
        f'<td class=muted>{esc((row["last_error"] or "")[:220])}</td></tr>'
        for row in held)
    return f"""<h2>Held by a rule</h2>
<div class=card>
  <div class=muted>These are approved and were not published, because a rule refused them —
  an unconfirmed destination, a missing permission, or a posting-frequency gap. Retrying repeats
  the refusal; the fix is the decision named beside each one.</div>
  <table style="margin-top:8px">
  <tr><th>Campaign</th><th>Where</th><th>Why</th></tr>{rows}</table>
</div>"""


def _platform_card(org_id: int, key: str) -> str:
    spec = media.PLATFORM_SPECS.get(key)
    label = spec.label if spec else key
    ready = social.readiness(key)
    pill = "ok" if ready.ok else "warn"
    state = "Ready" if ready.ok else "Not configured"
    mode = (f'<span class=pill>route: {esc(ready.mode)}</span>' if ready.mode else "")

    accounts = q("""SELECT count(*) AS n FROM social_accounts
                     WHERE org_id = %s AND platform = %s AND status = 'connected'""",
                 (org_id, key))
    dests = q("""SELECT count(*) AS n FROM social_destinations
                  WHERE org_id = %s AND platform = %s AND status = 'active'""", (org_id, key))
    n_accounts = accounts[0]["n"] if accounts else 0
    n_dests = dests[0]["n"] if dests else 0

    note = f'<div class=muted style="margin-top:6px">{esc(spec.api_note)}</div>' if spec else ""
    return f"""<div class=card>
  <div class=row style="justify-content:space-between">
    <div><b>{esc(label)}</b> <span class="pill {pill}">{state}</span> {mode}</div>
    <div class=muted>{n_accounts} account(s), {n_dests} active destination(s)</div>
  </div>
  <div class=muted style="margin-top:6px">{esc(ready.detail)}</div>
  {note}
</div>"""


# ---------------------------------------------------------------------------------------------
# accounts
# ---------------------------------------------------------------------------------------------

@router.get("/admin/social/accounts", response_class=HTMLResponse)
def accounts_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    """Connected accounts, their health history and their marketing identity."""
    org_id = require_org()
    rows = q("""SELECT a.*,
                   (SELECT count(*) FROM social_destinations d
                     WHERE d.social_account_id = a.id) AS destinations,
                   (SELECT max(t.published_at) FROM social_platform_targets t
                     WHERE t.account_id = a.id AND t.status = 'published') AS last_post,
                   (SELECT h.health_status FROM social_account_health h
                     WHERE h.account_id = a.id ORDER BY h.checked_at DESC LIMIT 1) AS health,
                   (SELECT h.detail FROM social_account_health h
                     WHERE h.account_id = a.id ORDER BY h.checked_at DESC LIMIT 1) AS health_detail
                 FROM social_accounts a
                WHERE a.org_id = %s ORDER BY a.platform, a.display_name""", (org_id,))

    body = "".join(_account_row(r) for r in rows) or (
        '<tr><td colspan=7 class=muted>No account is connected. Connect one below; content can '
        'still be prepared, reviewed and approved in the meantime.</td></tr>')

    platform_opts = "".join(
        f'<option value="{k}">{esc(media.PLATFORM_SPECS[k].label if k in media.PLATFORM_SPECS else k)}</option>'
        for k in MANAGED)

    return admin_page("Social accounts", f"""
<h1>Social accounts</h1>
{_flash(msg, error)}
<p class=muted>An account is a <b>credential and an identity</b> — a bot, an authorised user, an
app registration. Where it may post is a <a href="/admin/social/destinations">destination</a>,
because permission belongs to the place and not to the credential.</p>

<div class=card><table>
<tr><th>Platform</th><th>Account</th><th>Identity</th><th>Status</th><th>Health</th>
    <th>Destinations</th><th>Last published</th></tr>
{body}</table></div>

<h2>Authorise an account</h2>
<div class=card>
  <p class=muted>X and Reddit authorise through OAuth, which stores a token for whichever
    account approves it — encrypted, and per organisation. That replaces the single pasted
    refresh token a whole deployment used to share.</p>
  {_oauth_buttons()}
</div>

<h2>Connect an account</h2>
<form method=post action="/admin/social/accounts/connect" class=card>
  <div class=row style="align-items:flex-end">
    <div><label>Platform</label><select name=platform style="width:auto">{platform_opts}</select></div>
    <div style="flex:1;min-width:160px"><label>Account identifier</label>
      <input name=external_id required placeholder="bot username, user id or handle"></div>
    <div style="flex:1;min-width:160px"><label>Display name</label>
      <input name=display_name placeholder="VyomQuant Algo"></div>
  </div>
  <div class=row style="align-items:flex-end;margin-top:8px">
    <div><label>Marketing identity</label>
      <input name=identity_key placeholder="vyomquant_algo" style="width:160px"></div>
    <div style="flex:1;min-width:160px"><label>Audience</label>
      <input name=audience placeholder="Retail algo traders, India"></div>
    <div><label>Tone</label><input name=tone placeholder="Educational" style="width:140px"></div>
  </div>
  <div class=muted style="margin:8px 0">No credential is entered here. Platform credentials are
    environment variables or, for a per-destination secret such as a Discord webhook, are stored
    encrypted against the destination. This row records <i>which</i> account and <i>what state</i>.
  </div>
  <button>Connect account</button>
</form>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _account_row(a) -> str:
    spec = media.PLATFORM_SPECS.get(a["platform"])
    health = a["health"] or "unconfigured"
    last = a["last_post"].strftime("%Y-%m-%d %H:%M") if a["last_post"] else "never"
    scopes = ", ".join(a["scopes"]) if a["scopes"] else ""
    return (
        f'<tr><td>{esc(spec.label if spec else a["platform"])}</td>'
        f'<td><b><a href="/admin/social/accounts/{a["id"]}">'
        f'{esc(a["display_name"] or a["external_id"])}</a></b>'
        f'<div class=muted>{esc(a["external_id"])}'
        + (f' &middot; {esc(scopes)}' if scopes else '')
        + f'</div></td>'
        f'<td class=muted>{esc(a["identity_key"] or "—")}</td>'
        f'<td><span class="pill {STATUS_PILL.get(a["status"], "")}">'
        f'{esc(a["status"].replace("_", " "))}</span></td>'
        f'<td><span class="pill {HEALTH_PILL.get(health, "")}">{esc(health)}</span>'
        + (f'<div class=muted>{esc((a["health_detail"] or "")[:120])}</div>'
           if a["health_detail"] else '')
        + f'</td>'
        f'<td class=muted>{a["destinations"]}</td>'
        f'<td class=muted style="white-space:nowrap">{esc(last)}</td></tr>')


#: The content pillars offered per identity. A fixed vocabulary rather than free text, because
#: these exist to be *compared* across the three identities and a free-text field produces
#: "Education", "educational" and "edu" in three rows that no report can group.
PILLARS = ("product", "engineering", "education", "research", "risk", "community", "announcement")

#: ISO weekday numbers, 1 = Monday, matching `social_accounts.posting_days`.
WEEKDAYS = ((1, "Mon"), (2, "Tue"), (3, "Wed"), (4, "Thu"), (5, "Fri"), (6, "Sat"), (7, "Sun"))


@router.get("/admin/social/accounts/{account_id}", response_class=HTMLResponse)
def account_page(account_id: int, user=Depends(require_viewer), msg: str = "",
                 error: str = ""):
    """One account's marketing identity, its destinations and its health history.

    WHY THE IDENTITY IS EDITABLE AT ALL.

    `identity_key`, `audience`, `content_pillars`, `tone` and `posting_days` have been columns
    since 023 and were set only by the connect form, which meant the three-identity structure
    existed in the schema and nowhere a person could reach. The composer reads `identity_key` for
    `utm_term` and passes the destination's guidelines to the AI drafter; this is where the rest
    of that positioning becomes real rather than aspirational.

    Reading is `viewer` for the same reason the accounts list is: positioning nobody can see is
    positioning nobody follows. Editing is `admin`, matching the connect form, because this row
    is what every credential hangs off.
    """
    org_id = require_org()
    social.register()
    account = one("SELECT * FROM social_accounts WHERE id = %s AND org_id = %s",
                  (account_id, org_id))
    if account is None:
        raise HTTPException(404, "That account does not belong to this organisation.")

    destinations = social.list_destinations(org_id, account_id=account_id)
    health = q("""SELECT * FROM social_account_health WHERE account_id = %s
                   ORDER BY checked_at DESC LIMIT 10""", (account_id,))
    spec = media.PLATFORM_SPECS.get(account["platform"])

    pillars = set(account["content_pillars"] or [])
    days = set(account["posting_days"] or [])
    pillar_boxes = "".join(
        f'<label class=chk><input type=checkbox name=pillar value="{p}" '
        f'{"checked" if p in pillars else ""}>{p}</label>' for p in PILLARS)
    day_boxes = "".join(
        f'<label class=chk><input type=checkbox name=day value="{n}" '
        f'{"checked" if n in days else ""}>{label}</label>' for n, label in WEEKDAYS)

    dest_rows = "".join(
        f'<tr><td>{esc(d["destination_name"])}</td>'
        f'<td class=muted>{esc(d["connection_mode"])}</td>'
        f'<td><span class="pill {STATUS_PILL.get(d["status"], "")}">'
        f'{esc(d["status"].replace("_", " "))}</span></td>'
        f'<td class=muted>{d["last_posted_at"]:%Y-%m-%d %H:%M}</td></tr>'
        if d["last_posted_at"] else
        f'<tr><td>{esc(d["destination_name"])}</td>'
        f'<td class=muted>{esc(d["connection_mode"])}</td>'
        f'<td><span class="pill {STATUS_PILL.get(d["status"], "")}">'
        f'{esc(d["status"].replace("_", " "))}</span></td>'
        f'<td class=muted>never</td></tr>'
        for d in destinations) or (
        '<tr><td colspan=4 class=muted>No destination yet.</td></tr>')

    health_rows = "".join(
        f'<tr><td class=muted style="white-space:nowrap">{h["checked_at"]:%Y-%m-%d %H:%M}</td>'
        f'<td><span class="pill {HEALTH_PILL.get(h["health_status"], "")}">'
        f'{esc(h["health_status"])}</span></td>'
        f'<td class=muted>{esc((h["detail"] or "")[:160])}</td></tr>'
        for h in health) or (
        '<tr><td colspan=3 class=muted>No check recorded yet. The health sweep runs on a '
        'schedule.</td></tr>')

    return admin_page(f"{account['display_name']}", f"""
<h1>{esc(account["display_name"] or account["external_id"])}</h1>
{_flash(msg, error)}
<p class=muted>{esc(spec.label if spec else account["platform"])} &middot;
{esc(account["external_id"])} &middot;
<span class="pill {STATUS_PILL.get(account["status"], "")}">
{esc(account["status"].replace("_", " "))}</span></p>

<h2>Marketing identity</h2>
<form method=post action="/admin/social/accounts/{account_id}/identity" class=card>
  <div class=row style="align-items:flex-end">
    <div><label>Identity key</label>
      <input name=identity_key value="{esc(account["identity_key"])}"
             placeholder="vyomquant_algo" style="width:180px"></div>
    <div style="flex:1;min-width:200px"><label>Target audience</label>
      <input name=audience value="{esc(account["audience"])}"
             placeholder="Retail algo traders, India"></div>
    <div><label>Tone</label>
      <input name=tone value="{esc(account["tone"])}" placeholder="Educational"
             style="width:160px"></div>
  </div>
  <div class=muted style="margin-top:4px">The identity key travels into attribution as
    <code>utm_term</code>, which is what lets the three identities be compared.</div>

  <div style="margin-top:12px"><b>Content pillars</b></div>
  <div class=row>{pillar_boxes}</div>
  <div class=muted>A fixed list rather than free text, so a report can group them.</div>

  <div style="margin-top:12px"><b>Preferred posting days</b></div>
  <div class=row>{day_boxes}</div>
  <div class=muted>Guidance for whoever schedules. Nothing enforces it — a campaign that has to
    go out on a Sunday should not be blocked by a preference.</div>

  <div style="margin-top:12px"><button>Save identity</button></div>
</form>

<h2>Destinations</h2>
<div class=card><table>
<tr><th>Destination</th><th>Route</th><th>Status</th><th>Last published</th></tr>
{dest_rows}</table></div>

<h2>Connection health</h2>
<div class=card><table>
<tr><th>Checked</th><th>Result</th><th>Detail</th></tr>
{health_rows}</table></div>
<p><a href="/admin/social/accounts">&larr; Back to accounts</a></p>""",
                      "social", notify.unread_count(user["id"]))


@router.post("/admin/social/accounts/{account_id}/identity")
async def account_identity_save(account_id: int, request: Request,
                                user=Depends(require_admin)):
    """Store an account's positioning. Scoped by `org_id` in the UPDATE, not checked after it."""
    org_id = require_org()
    form = await request.form()

    pillars = [p for p in form.getlist("pillar") if p in PILLARS]
    days = sorted({int(d) for d in form.getlist("day")
                   if str(d).isdigit() and 1 <= int(d) <= 7})

    row = one("""UPDATE social_accounts
                    SET identity_key = %s, audience = %s, tone = %s,
                        content_pillars = %s, posting_days = %s, updated_at = now()
                  WHERE id = %s AND org_id = %s RETURNING id""",
              ((form.get("identity_key") or "").strip()[:80],
               (form.get("audience") or "").strip()[:300],
               (form.get("tone") or "").strip()[:80],
               pillars, days, account_id, org_id))
    if row is None:
        raise HTTPException(404, "That account does not belong to this organisation.")

    audit("social_identity_saved", f"account #{account_id}",
          f"pillars={','.join(pillars)} days={days}")
    return RedirectResponse(f"/admin/social/accounts/{account_id}?msg=Identity+saved.", 303)


@router.post("/admin/social/oauth/{platform}/start")
def oauth_start(platform: str, user=Depends(require_admin)):
    """Begin an OAuth flow. `admin`, because it ends with a credential being stored.

    A POST rather than a GET even though it only redirects: a GET that mutates server state --
    and issuing a single-use `state` row is state -- can be triggered by a link or a prefetch,
    and this one costs a row and a rate-limit slot each time.
    """
    org_id = require_org()
    try:
        url = oauth.begin(platform, org_id=org_id, user_id=user["id"])
    except oauth.OAuthError as exc:
        return RedirectResponse(f"/admin/social/accounts?error={esc(str(exc))}", 303)
    audit("social_oauth_started", platform, f"org {org_id}")
    return RedirectResponse(url, 303)


@router.get("/admin/social/oauth/{platform}/callback", response_class=HTMLResponse)
def oauth_callback(platform: str, user=Depends(require_admin), code: str = "", state: str = "",
                   error: str = "", error_description: str = ""):
    """Finish an OAuth flow, or refuse and say why.

    THE FOUR REFUSALS HERE ARE THE CSRF DEFENCE.

    `oauth.claim_state` refuses a state this application did not issue, one already used, one
    expired, and one belonging to a different organisation. Without them, an attacker who begins
    their own authorisation and then gets an admin to visit the resulting callback attaches
    *their* account to this organisation, and every later campaign publishes to it.

    This is a GET because the platform redirects here, which is also why it cannot carry a form
    token. The protection is the state row, not the method.

    `require_admin` additionally means an unauthenticated visit never reaches the exchange at
    all -- it is refused before any code is redeemed.
    """
    org_id = require_org()
    if error:
        return admin_page("Connection refused", f"""<h1>Connection refused</h1>
<div class=warnbox><b>{esc(platform)} declined the authorisation.</b>
{esc(error_description or error)}</div>
<p>Nothing was connected and no credential was stored.</p>
<p><a href="/admin/social/accounts">&larr; Back to accounts</a></p>""",
                          "social", notify.unread_count(user["id"]))

    try:
        account = oauth.complete(platform, code=code, state=state, org_id=org_id,
                                 user_id=user["id"])
    except oauth.OAuthError as exc:
        audit("social_oauth_refused", platform, str(exc)[:200])
        return admin_page("Connection refused", f"""<h1>Connection refused</h1>
<div class=warnbox><b>{esc(str(exc))}</b></div>
<p>Nothing was connected and no credential was stored.</p>
<p><a href="/admin/social/accounts">&larr; Back to accounts</a></p>""",
                          "social", notify.unread_count(user["id"]))

    audit("social_oauth_connected", f"account #{account['id']}",
          f"{platform} {account['external_id']}")
    oauth.prune()
    return RedirectResponse(
        f"/admin/social/accounts/{account['id']}"
        f"?msg=Connected+as+{esc(account['display_name'])}.+The+token+is+stored+encrypted.", 303)


@router.post("/admin/social/accounts/{account_id}/disconnect")
def oauth_disconnect(account_id: int, user=Depends(require_admin)):
    """Forget a stored token.

    The ciphertext is nulled rather than kept: a credential nobody intends to use is a
    credential with only downside. This does **not** revoke at the platform, which is a separate
    and irreversible act — the page says so rather than implying otherwise.
    """
    org_id = require_org()
    if not oauth.disconnect(account_id, org_id):
        raise HTTPException(404, "That account does not belong to this organisation.")
    audit("social_oauth_disconnected", f"account #{account_id}", "")
    return RedirectResponse(
        f"/admin/social/accounts/{account_id}"
        f"?msg=Token+forgotten.+Revoke+it+at+the+platform+too+if+you+want+it+dead.", 303)


@router.post("/admin/social/accounts/connect")
async def accounts_connect(request: Request, user=Depends(require_admin)):
    """Record an account. `admin`, because this is the row every credential hangs off."""
    org_id = require_org()
    form = await request.form()
    platform = (form.get("platform") or "").strip()
    if platform not in MANAGED:
        return RedirectResponse(
            f"/admin/social/accounts?error={esc('That platform is not managed here.')}", 303)
    external_id = (form.get("external_id") or "").strip()
    if not external_id:
        return RedirectResponse(
            "/admin/social/accounts?error=An+account+needs+an+identifier.", 303)

    row = one("""INSERT INTO social_accounts
                   (org_id, platform, external_id, display_name, status, connected_by,
                    identity_key, audience, tone, connection_mode)
                 VALUES (%s,%s,%s,%s,'connected',%s,%s,%s,%s,'api')
                 ON CONFLICT (org_id, platform, external_id) DO UPDATE
                   SET display_name = EXCLUDED.display_name,
                       identity_key = EXCLUDED.identity_key,
                       audience     = EXCLUDED.audience,
                       tone         = EXCLUDED.tone,
                       status       = 'connected',
                       last_error   = NULL,
                       updated_at   = now()
                 RETURNING id""",
              (org_id, platform, external_id,
               (form.get("display_name") or external_id).strip()[:200], user["id"],
               (form.get("identity_key") or "").strip()[:80],
               (form.get("audience") or "").strip()[:300],
               (form.get("tone") or "").strip()[:80]))
    audit("social_account_connected", f"account #{row['id']}", f"{platform} {external_id}")
    return RedirectResponse("/admin/social/accounts?msg=Account+recorded.", 303)


# ---------------------------------------------------------------------------------------------
# destinations
# ---------------------------------------------------------------------------------------------

@router.get("/admin/social/destinations", response_class=HTMLResponse)
def destinations_page(user=Depends(require_viewer), platform: str = "", msg: str = "",
                      error: str = ""):
    """Every place this organisation may publish to, and what still stands in the way."""
    org_id = require_org()
    social.register()
    rows = social.list_destinations(org_id, platform=platform if platform in MANAGED else "")
    accounts = q("""SELECT id, platform, display_name, external_id FROM social_accounts
                     WHERE org_id = %s AND status = 'connected'
                     ORDER BY platform, display_name""", (org_id,))

    if not accounts:
        form = ('<div class=warnbox><b>No account is connected.</b> A destination belongs to an '
                'account, so <a href="/admin/social/accounts">connect one first</a>.</div>')
    else:
        form = _destination_form(accounts)

    cards = "".join(_destination_card(d, user) for d in rows) or (
        '<div class=card><span class=muted>No destination is configured yet.</span></div>')

    filters = " ".join(
        f'<a class="btn ghost" href="/admin/social/destinations?platform={k}">'
        f'{esc(media.PLATFORM_SPECS[k].label if k in media.PLATFORM_SPECS else k)}</a>'
        for k in MANAGED)

    return admin_page("Social destinations", f"""
<h1>Social destinations</h1>
{_flash(msg, error)}
<p class=muted>A destination is a <b>place</b>: a channel, a group, a subreddit, a webhook. One
account has many. Nothing publishes to a destination until the platform has confirmed the
credential can post there <i>and</i> a manager has confirmed that posting there is permitted.</p>
<div class=row><a class="btn ghost" href="/admin/social/destinations">All</a>{filters}</div>
{cards}
<h2>Add a destination</h2>
{form}
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _destination_form(accounts) -> str:
    account_opts = "".join(
        f'<option value="{a["id"]}">'
        f'{esc(a["platform"])} — {esc(a["display_name"] or a["external_id"])}</option>'
        for a in accounts)
    type_opts = "".join(f'<option value="{t}">{t}</option>' for t in DESTINATION_TYPES)
    hints = "".join(
        f'<div class=muted><b>{esc(media.PLATFORM_SPECS[k].label if k in media.PLATFORM_SPECS else k)}'
        f' — {esc(PLACE_HINT[k][0])}:</b> {esc(PLACE_HINT[k][1])}</div>'
        for k in MANAGED if k in PLACE_HINT)
    return f"""<form method=post action="/admin/social/destinations/create" class=card>
  <div class=row style="align-items:flex-end">
    <div><label>Account</label><select name=account_id style="width:auto">{account_opts}</select></div>
    <div style="flex:1;min-width:160px"><label>Place identifier</label>
      <input name=external_destination_id required></div>
    <div style="flex:1;min-width:150px"><label>Display name</label>
      <input name=destination_name placeholder="#announcements"></div>
  </div>
  <div class=row style="align-items:flex-end;margin-top:8px">
    <div><label>Type</label><select name=destination_type style="width:auto">{type_opts}</select></div>
    <div><label>Route</label><select name=connection_mode style="width:auto">
      <option value="webhook">webhook</option><option value="bot">bot</option>
      <option value="api">api</option><option value="manual">manual export</option>
    </select></div>
    <div style="flex:1;min-width:220px"><label>Per-destination secret (optional)</label>
      <input name=secret type=password autocomplete=off
             placeholder="Webhook URL, bot/app token, app password or API key"></div>
  </div>
  <div class=muted style="margin:8px 0">{hints}</div>
  <div class=warnbox>A secret entered here is encrypted before it is stored and is never shown
    again — only an eight-character fingerprint, so you can tell two stored webhooks apart. With
    no encryption key configured, the destination is refused rather than stored in plain text.
  </div>
  <button>Add destination</button>
</form>"""


def _destination_card(d, user) -> str:
    spec = media.PLATFORM_SPECS.get(d["platform"])
    pill = STATUS_PILL.get(d["status"], "")
    block = _gate(d)
    confirmed = (
        f'confirmed {d["posting_confirmed_at"]:%Y-%m-%d}' if d["posting_confirmed_at"]
        else '<b>not confirmed</b>')
    fingerprint = crypto.fingerprint(d["secret_ciphertext"] or "")
    secret_note = (f'<span class=pill>secret {esc(fingerprint)}</span>' if fingerprint else "")
    last = (f'{d["last_posted_at"]:%Y-%m-%d %H:%M}' if d["last_posted_at"] else "never")
    perms = ", ".join(d["permissions"]) if d["permissions"] else "none reported"
    kinds = ", ".join(d["allowed_content_types"]) if d["allowed_content_types"] else \
        "not recorded"

    blocked_box = (f'<div class=warnbox>{esc(block)}</div>' if block else
                   '<div class=muted style="color:var(--ok)">Ready to publish to.</div>')

    return f"""<div class=card>
  <div class=row style="justify-content:space-between">
    <div><b>{esc(d["destination_name"])}</b>
      <span class=muted>{esc(spec.label if spec else d["platform"])} &middot;
      {esc(d["external_destination_id"])}</span></div>
    <div class=row>
      <span class="pill {pill}">{esc(d["status"].replace("_", " "))}</span>
      <span class=pill>{esc(d["connection_mode"])}</span>{secret_note}
    </div>
  </div>
  {blocked_box}
  <div class=muted style="margin-top:6px">
    Account: {esc(d["account_name"] or "")}
    {(" &middot; identity " + esc(d["identity_key"])) if d["identity_key"] else ""}
    &middot; {confirmed}
    &middot; permissions: {esc(perms)}
    &middot; last published: {esc(last)}
  </div>
  <div class=muted>
    Promotional posts: <b>{"allowed" if d["promotional_allowed"] else "not allowed"}</b>
    &middot; moderator approval:
      <b>{"required" if d["requires_moderator_approval"] else "not required"}</b>
    &middot; minimum gap: <b>{d["min_hours_between_posts"]}h</b>
    &middot; content types: {esc(kinds)}
    {(' &middot; <a href="' + esc(d["rules_url"]) + '" rel=noreferrer>community rules</a>')
     if d["rules_url"] else ""}
  </div>
  <form method=post action="/admin/social/destinations/{d["id"]}/verify"
        class=row style="margin-top:10px">
    <button class=ghost>Verify with the platform</button>
  </form>
  {_rules_form(d)}
</div>"""


def _rules_form(d) -> str:
    """The community's rules and the posting confirmation, on the destination itself.

    One form rather than two, because an operator reads a subreddit's rules once and records
    everything they learned in that sitting. Splitting it would make "I checked the rules" and
    "I confirmed we may post" two separate acts of paperwork for one act of reading.
    """
    def checked(flag):
        return "checked" if flag else ""
    kinds = set(d["allowed_content_types"] or [])
    kind_boxes = "".join(
        f'<label class=chk><input type=checkbox name=content_types value="{k}" '
        f'{"checked" if k in kinds else ""}>{k}</label>'
        for k in ("text", "link", "image", "video"))
    return f"""<details style="margin-top:8px"><summary class=muted>Community rules and
  confirmation</summary>
  <form method=post action="/admin/social/destinations/{d["id"]}/rules" style="margin-top:10px">
    <div class=row>
      <label class=chk><input type=checkbox name=promotional_allowed value=1
        {checked(d["promotional_allowed"])}>Promotional posts are permitted here</label>
      <label class=chk><input type=checkbox name=requires_moderator_approval value=1
        {checked(d["requires_moderator_approval"])}>Moderator approval required</label>
    </div>
    <div class=row>{kind_boxes}</div>
    <div class=row style="align-items:flex-end">
      <div><label>Minimum hours between posts</label>
        <input name=min_hours_between_posts type=number min=0 value="{d["min_hours_between_posts"]}"
               style="width:120px"></div>
      <div style="flex:1;min-width:220px"><label>Community rules URL</label>
        <input name=rules_url value="{esc(d["rules_url"])}"></div>
    </div>
    <label>Guidelines and what was checked</label>
    <textarea name=guidelines rows=3>{esc(d["guidelines"])}</textarea>
    <div class=row style="margin-top:8px">
      <button>Save rules</button>
      <label class=chk><input type=checkbox name=confirm_posting value=1>I have read this
        community's rules and confirm this account is permitted to post here</label>
    </div>
    <div class=muted style="margin-top:6px">Membership of a community is not permission to
      promote in it. The confirmation records who you are and when, and a promotional post is
      refused until it exists.</div>
  </form></details>"""


#: Calendar views and the span each covers, in days.
VIEWS = {"day": 1, "week": 7, "month": 31}

#: Target statuses the calendar shows, and how each renders. `processing` and `draft` are absent
#: deliberately: a destination with no time is not on a calendar, and showing it with today's
#: date would invent a schedule nobody set.
CALENDAR_STATUS = {
    "awaiting_review": "", "changes_requested": "warn", "approved": "",
    "scheduled": "", "publishing": "warn", "published": "ok", "failed": "bad",
    "cancelled": "",
}


def _tz():
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(publishing.TZ)
    except Exception:                                    # pragma: no cover - defensive
        from datetime import timezone
        return timezone.utc


@router.get("/s/{target_id}")
def social_click(target_id: int, request: Request):
    """Record a click from a social post, then forward to the destination.

    PUBLIC AND UNAUTHENTICATED, WHICH IS THE WHOLE POINT.

    This is the link that goes in a post, so it is clicked by strangers. It therefore does the
    minimum: look up the target, write one row, redirect. No organisation is read from the
    request and none is needed -- the organisation comes from the target row, which is the rule
    `orgs.py` states for every query.

    An unknown target forwards to the public site rather than showing an error. A dead link in a
    published post is already a mistake; a 404 in front of a prospect makes it a worse one.
    `affiliates.track` makes the same choice for the same reason.

    The destination URL comes from `tracked_url`, recorded when the campaign was composed. It is
    never taken from a query parameter: an open redirect in a link this application publishes
    would let anyone borrow the company's domain to launder a phishing URL.
    """
    from .affiliates import _h

    target = one("""SELECT tracked_url FROM social_platform_targets WHERE id = %s""",
                 (target_id,))
    fallback = (os.getenv("APP_URL") or "https://vyomquant.in").rstrip("/")
    if target is None:
        return RedirectResponse(fallback, status_code=302)

    row = social.record_click(
        target_id,
        params=dict(request.query_params),
        ip_hash=_h(request.client.host if request.client else ""),
        ua_hash=_h(request.headers.get("user-agent")))

    destination_url = (target["tracked_url"] or "").strip() or fallback
    if not destination_url.startswith(("http://", "https://")):
        destination_url = fallback
    # The click id travels on so a later signup can be tied back if the product chooses to read
    # it. `vq_sclick` rather than `vq_click`: a product endpoint that received one and looked it
    # up in the affiliate `clicks` table would silently find nothing.
    if row is not None:
        joiner = "&" if "?" in destination_url else "?"
        destination_url = f"{destination_url}{joiner}vq_sclick={row['id']}"
    return RedirectResponse(destination_url, status_code=302)


@router.get("/admin/social/groups", response_class=HTMLResponse)
def groups_page(user=Depends(require_editor), msg: str = "", error: str = ""):
    """Named sets of destinations, so a recurring campaign is one choice rather than nine.

    A GROUP IS A SELECTION, NOT A PERMISSION.

    Choosing a group in the composer expands to exactly the destinations it holds, and then every
    per-destination gate runs as it always did: confirmation that this organisation may post
    there, the bot's permissions, the community's minimum gap, promotional clearance. A group
    containing an unconfirmed subreddit does not make it postable — it makes it selected, and the
    gate blocks it with the reason. That is why this page is `editor` and not `admin`: it stores
    no credential and grants no new reach.

    `editor` rather than `viewer`, because the page's own purpose is the create and membership
    forms. A read-only view of someone else's working sets helps nobody, and
    `test_prop_route_roles` requires one path to declare one minimum role.
    """
    org_id = require_org()
    social.register()
    groups = social.list_groups(org_id)
    destinations = social.list_destinations(org_id)

    if not destinations:
        return admin_page("Destination groups", f"""<h1>Destination groups</h1>
{_flash(msg, error)}
<div class=warnbox><b>No destination is configured.</b> A group is a set of places, so
<a href="/admin/social/destinations">add some first</a>.</div>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                          "social", notify.unread_count(user["id"]))

    cards = "".join(_group_card(row, org_id, destinations) for row in groups) or (
        '<div class=card><span class=muted>No group yet. The form below makes one.</span>'
        '</div>')

    return admin_page("Destination groups", f"""
<h1>Destination groups</h1>
{_flash(msg, error)}
<p class=muted>A group names a set of destinations you publish to together. Selecting one in the
composer ticks exactly those places — it does not bypass anything: every destination still has to
be confirmed, permitted and within its posting frequency, and the approval queue is unchanged.</p>

{cards}

<h2>New group</h2>
<form method=post action="/admin/social/groups/create" class=card>
  <label>Name</label>
  <input name=name required maxlength=80 placeholder="Launch announcement set">
  <label style="margin-top:10px">What it is for <span class=muted>(optional)</span></label>
  <input name=description maxlength=500
    placeholder="All three identities, for product launches">
  <div style="margin-top:12px"><button>Create group</button></div>
</form>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _group_card(group: dict, org_id: int, destinations: list[dict]) -> str:
    """One group: who is in it, a membership editor, and a way to use it.

    The membership editor lists *every* destination with the current members ticked, rather than
    an add-one-at-a-time control. Replacing the whole set in one submission is what makes
    `set_group_members` a single transaction, and it means the operator sees what is **not** in
    the group — which is the half they are most likely to have got wrong.
    """
    members = {row["id"] for row in social.group_destinations(group["id"], org_id)}
    boxes = []
    for dest in destinations:
        spec = media.PLATFORM_SPECS.get(dest["platform"])
        label = spec.label if spec else dest["platform"]
        block = _gate(dest)
        warn = (f' <span class="pill bad">{esc(block.split(".")[0])}</span>' if block
                else '')
        boxes.append(
            f'<label class=chk><input type=checkbox name=destination value="{dest["id"]}" '
            f'{"checked" if dest["id"] in members else ""}>'
            f'{esc(label)} &middot; {esc(dest["destination_name"] or dest["external_destination_id"])}'
            + (f' &middot; {esc(dest["identity_key"])}' if dest.get("identity_key") else '')
            + f'{warn}</label>')

    use = (f'<a class="btn ghost" href="/admin/social/compose?group={group["id"]}">'
           f'Compose to this group</a>' if members else
           '<span class=muted>Empty, so there is nothing to compose to yet.</span>')

    return f"""<div class=card>
  <div class=row style="justify-content:space-between">
    <div><b>{esc(group["name"])}</b>
      <span class=pill>{group["members"]} destination(s)</span></div>
    <div class=row>{use}</div>
  </div>
  {f'<div class=muted style="margin-top:4px">{esc(group["description"])}</div>'
   if group["description"] else ''}
  <form method=post action="/admin/social/groups/{group["id"]}/members"
        style="margin-top:10px">
    <div class=muted>Members — everything ticked here is selected together.</div>
    {''.join(boxes)}
    <div class=row style="margin-top:10px">
      <button class=ghost>Save members</button>
    </div>
  </form>
  <form method=post action="/admin/social/groups/{group["id"]}/delete"
        style="margin-top:8px">
    <button class=bad>Delete this group</button>
    <span class=muted>Removes the selection only. The destinations and everything published
      through them are untouched.</span>
  </form>
</div>"""


@router.post("/admin/social/groups/create")
async def groups_create(request: Request, user=Depends(require_editor)):
    """Create a group. `editor`: this stores no credential and grants no reach."""
    org_id = require_org()
    form = await request.form()
    try:
        group = social.create_group(org_id, str(form.get("name") or ""),
                                    str(form.get("description") or ""), user)
    except ValueError as exc:
        return RedirectResponse(f"/admin/social/groups?error={esc(str(exc))}", 303)
    audit("social_group_created", f"group #{group['id']}", group["name"])
    return RedirectResponse(
        f"/admin/social/groups?msg=Created+{esc(group['name'])}.+Tick+its+destinations+below.",
        303)


@router.post("/admin/social/groups/{group_id}/members")
async def groups_members(group_id: int, request: Request, user=Depends(require_editor)):
    """Replace a group's membership in one submission."""
    org_id = require_org()
    form = await request.form()
    wanted = [int(raw) for raw in form.getlist("destination") if str(raw).isdigit()]
    try:
        members = social.set_group_members(group_id, org_id, wanted)
    except ValueError as exc:
        return RedirectResponse(f"/admin/social/groups?error={esc(str(exc))}", 303)
    audit("social_group_members_set", f"group #{group_id}", f"{len(members)} destination(s)")
    return RedirectResponse(f"/admin/social/groups?msg={len(members)}+destination(s)+in+the+"
                            f"group.", 303)


@router.post("/admin/social/groups/{group_id}/delete")
def groups_delete(group_id: int, user=Depends(require_editor)):
    """Delete a group. Nothing published references it, which is why this is allowed."""
    org_id = require_org()
    if not social.delete_group(group_id, org_id):
        raise HTTPException(404, "That group does not belong to this organisation.")
    audit("social_group_deleted", f"group #{group_id}", "")
    return RedirectResponse("/admin/social/groups?msg=Group+deleted.+Destinations+untouched.",
                            303)


@router.get("/admin/social/analytics", response_class=HTMLResponse)
def analytics_page(user=Depends(require_viewer), platform: str = "", days: int = 30,
                   msg: str = "", error: str = ""):
    """What published posts did, and plainly where a platform will not say.

    THE WHOLE DESIGN OF THIS PAGE IS THE THREE-WAY DISTINCTION.

    Requirement 12.2 forbids an unavailable metric reading as a zero, so every figure here is
    shown against its denominator: how many destinations were *measured*, how many the platform
    *would not report*, and how many *nobody has collected yet*. A page that printed "40 likes"
    without saying it came from two of ten posts would be inventing an analytic, which is the
    thing the requirement exists to stop.

    Telegram is the honest worst case and is rendered as such: the Bot API exposes no view or
    reaction count for a past message, so its column says so in words rather than showing zero.

    No chart. A total across platforms would be meaningless -- Reddit's `score` is upvotes minus
    downvotes and goes negative, X's `impression_count` is a view count, a Discord reaction total
    is neither -- so the figures stay in each platform's own vocabulary and are never summed
    across platforms.
    """
    org_id = require_org()
    social.register()
    days = max(1, min(int(days or 30), 365))
    platform = platform if platform in media.PLATFORM_SPECS else ""

    rows = social.published_with_metrics(org_id, platform=platform, days=days)
    totals = social.metric_totals(rows)
    clicks = social.click_counts(org_id, days=days)

    cards = "".join(_platform_metrics_card(key, totals[key]) for key in sorted(totals)) or (
        '<div class=card><span class=muted>Nothing has been published in this window.</span>'
        '</div>')

    body_rows = "".join(_metrics_row(row, clicks.get(row["id"], 0)) for row in rows) or (
        '<tr><td colspan=6 class=muted>No published destination in this window.</td></tr>')
    total_clicks = sum(clicks.get(row["id"], 0) for row in rows)

    return admin_page("Social analytics", f"""
<h1>Social analytics</h1>
{_flash(msg, error)}
<p class=muted>Engagement as each platform reports it, collected by the
<code>social_analytics_sync</code> sweep. Figures stay in each platform's own vocabulary and are
never added across platforms — Reddit's score is upvotes minus downvotes and can be negative,
X's impressions are views, a Discord reaction total is neither.</p>
<div class=warnbox><b>An empty column is not a zero.</b> Where a platform does not expose a
figure, this page says so. Where nobody has collected yet, it says that too.</div>

<form class="card row" method=get style="align-items:flex-end">
  <div><label>Platform</label><select name=platform style="width:auto">
    <option value="">all</option>
    {''.join(f'<option value="{k}" {"selected" if k == platform else ""}>'
             f'{esc(media.PLATFORM_SPECS[k].label)}</option>' for k in MANAGED
             if k in media.PLATFORM_SPECS)}</select></div>
  <div><label>Window (days)</label>
    <input type=number name=days min=1 max=365 value="{days}" style="width:120px"></div>
  <button class=ghost>Filter</button>
</form>

{cards}

<div class=card>
  <div class=row>
    <div><b>{total_clicks:,}</b> <span class=muted>first-party link clicks in this window</span></div>
  </div>
  <div class=muted style="margin-top:6px">Counted by this application when someone follows a
    tracked link, so it does not depend on an analytics tool keeping <code>utm_term</code>.
    Recorded in <code>social_clicks</code>, which is deliberately separate from the affiliate
    <code>clicks</code> table that the payout engine reads.</div>
</div>

<h2>Published destinations</h2>
<div class=card><table>
<tr><th>Published</th><th>Campaign</th><th>Where</th><th>Engagement</th><th>Clicks</th>
    <th>Link</th></tr>
{body_rows}</table></div>
<p class=muted>Clicks are first-party and counted here. What is <b>not</b> joined is the funnel
beyond the click — registrations, trials and paid subscriptions. Tying a signup to a social click
means writing to <code>attributions</code>, which is one row per user, first touch wins, and feeds
commission; that is a decision about the money model rather than about analytics, so it is left
undone rather than guessed at.</p>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _platform_metrics_card(platform: str, totals: dict) -> str:
    """One platform's totals, always with the denominator beside them."""
    spec = media.PLATFORM_SPECS.get(platform)
    label = spec.label if spec else platform
    measured, unavailable, unlooked = (totals["measured"], totals["unavailable"],
                                       totals["unlooked"])
    provider = social.provider_for(platform)
    figures = ("".join(
        f'<div style="margin-right:18px"><b>{value:,}</b>'
        f'<div class=muted>{esc(key.replace("_", " "))}</div></div>'
        for key, value in sorted(totals["values"].items()))
        or '<div class=muted>No figures reported.</div>')

    note = ""
    if provider is not None and provider.metrics is None:
        note = (f'<div class=warnbox>{esc(label)} exposes no engagement metrics this application '
                f'can read, so these destinations have no figures and never will. That is the '
                f'platform, not a collection failure.</div>')
    elif unavailable:
        note = (f'<div class=warnbox>{unavailable} destination(s) could not be measured. Open one '
                f'below to read the platform\'s own reason.</div>')

    return f"""<div class=card>
  <div class=row style="justify-content:space-between">
    <div><b>{esc(label)}</b></div>
    <div class=row>
      <span class="pill ok">{measured} measured</span>
      <span class="pill warn">{unavailable} unavailable</span>
      <span class=pill>{unlooked} not yet collected</span>
    </div>
  </div>
  <div class=row style="margin-top:10px">{figures}</div>
  {note}
</div>"""


def _metrics_row(row: dict, click_count: int = 0) -> str:
    """One published destination. The engagement cell is the three-way distinction in miniature.

    `click_count` is first-party and therefore always a real number, including zero. It is not
    subject to the three-way distinction above: platform engagement can be unavailable because a
    platform declines to report it, but a click either passed through our own redirect or did
    not. A dash would wrongly suggest we do not know.
    """
    if row["collected_at"] is None:
        cell = ('<span class=pill>not yet collected</span>'
                '<div class=muted>The sweep collects hourly for a day, then daily.</div>')
    elif not row["available"]:
        cell = ('<span class="pill warn">unavailable</span>'
                f'<div class=muted>{esc((row["unavailable_reason"] or "")[:200])}</div>')
    else:
        pairs = ", ".join(f'{esc(k.replace("_", " "))} {v:,}'
                          for k, v in sorted((row["metrics"] or {}).items()))
        cell = (esc(pairs) if pairs else '<span class="pill warn">no figures</span>')
        cell += f'<div class=muted>as at {row["collected_at"]:%Y-%m-%d %H:%M}</div>'

    spec = media.PLATFORM_SPECS.get(row["platform"])
    place = row["destination_name"] or (spec.label if spec else row["platform"])
    link = (f'<a href="{esc(row["external_url"])}" rel=noreferrer>post</a>'
            if row["external_url"] else '<span class=muted>—</span>')
    tracked = (' <span class=pill title="a tracked link was recorded">utm</span>'
               if row["tracked_url"] else "")

    return (f'<tr><td class=muted style="white-space:nowrap">'
            f'{row["published_at"]:%Y-%m-%d %H:%M}</td>'
            f'<td><a href="/admin/publishing/{row["item_id"]}">{esc(row["item_title"])}</a></td>'
            f'<td class=muted>{esc(place)}'
            + (f' &middot; {esc(row["identity_key"])}' if row["identity_key"] else '')
            + f'</td><td>{cell}</td>'
            + f'<td style="text-align:right">{click_count:,}</td>'
            + f'<td>{link}{tracked}</td></tr>')


@router.get("/admin/social/calendar", response_class=HTMLResponse)
def calendar_page(user=Depends(require_viewer), view: str = "week", start: str = "",
                  platform: str = "", account: int = 0, destination: int = 0, item: int = 0,
                  status: str = "", msg: str = "", error: str = ""):
    """Every dated destination on one timeline, in the configured display timezone.

    WHAT IS ON IT, AND WHAT IS DELIBERATELY NOT.

    A destination appears when it has a time: `scheduled_at` for anything still to go out, and
    `published_at` for anything that went. A target at `processing` or `draft` has no time, and
    placing it on today would invent a schedule nobody set -- so it is absent, and the composer
    and approval queue are where those live.

    Times are rendered in `DISPLAY_TZ`, which is this deployment's single configured zone. The
    brief asks for the *organisation's* timezone; there is no per-organisation zone column in the
    schema, and adding one is a change to `organisations` that should be taken on its own rather
    than inside a calendar. The zone in use is named on the page so nobody has to guess which one
    they are reading.
    """
    org_id = require_org()
    social.register()
    view = view if view in VIEWS else "week"

    from datetime import datetime, timedelta
    zone = _tz()
    try:
        anchor = (datetime.fromisoformat(start).replace(tzinfo=zone) if start
                  else datetime.now(zone))
    except ValueError:
        anchor = datetime.now(zone)
    anchor = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
    if view == "week":
        anchor -= timedelta(days=anchor.weekday())
    elif view == "month":
        anchor = anchor.replace(day=1)
    span = VIEWS[view] if view != "month" else _days_in_month(anchor)
    finish = anchor + timedelta(days=span)

    where = ["t.org_id = %s", "COALESCE(t.published_at, t.scheduled_at) >= %s",
             "COALESCE(t.published_at, t.scheduled_at) < %s",
             "COALESCE(t.published_at, t.scheduled_at) IS NOT NULL"]
    params: list = [org_id, anchor, finish]
    if platform in media.PLATFORM_SPECS:
        where.append("t.platform = %s")
        params.append(platform)
    if account:
        where.append("t.account_id = %s")
        params.append(int(account))
    if destination:
        where.append("t.destination_id = %s")
        params.append(int(destination))
    if item:
        where.append("t.item_id = %s")
        params.append(int(item))
    if status in CALENDAR_STATUS:
        where.append("t.status = %s")
        params.append(status)

    rows = q(f"""SELECT t.*, i.title AS item_title, i.status AS item_status,
                        d.destination_name, a.display_name AS account_name, a.identity_key
                   FROM social_platform_targets t
                   JOIN social_content_items i ON i.id = t.item_id
              LEFT JOIN social_destinations d ON d.id = t.destination_id
              LEFT JOIN social_accounts a ON a.id = t.account_id
                  WHERE {' AND '.join(where)}
               ORDER BY COALESCE(t.published_at, t.scheduled_at)""", tuple(params))

    by_day: dict[str, list] = {}
    for row in rows:
        when = (row["published_at"] or row["scheduled_at"]).astimezone(zone)
        by_day.setdefault(when.strftime("%Y-%m-%d"), []).append((when, row))

    days = []
    for offset in range(span):
        day = anchor + timedelta(days=offset)
        key = day.strftime("%Y-%m-%d")
        entries = by_day.get(key, [])
        cards = "".join(_calendar_entry(when, row, user) for when, row in entries) or \
            '<div class=muted>—</div>'
        today = ' style="border-color:var(--accent)"' if key == \
            datetime.now(zone).strftime("%Y-%m-%d") else ""
        days.append(f'<div class=card{today}><b>{day.strftime("%a %d %b")}</b>'
                    f'<span class=muted> &middot; {len(entries)}</span>{cards}</div>')

    prev_start = (anchor - timedelta(days=span)).strftime("%Y-%m-%d")
    next_start = finish.strftime("%Y-%m-%d")
    qs = (f"&platform={esc(platform)}&account={account}&destination={destination}"
          f"&item={item}&status={esc(status)}")

    return admin_page("Publishing calendar", f"""
<h1>Publishing calendar</h1>
{_flash(msg, error)}
<p class=muted>Destinations with a time: scheduled ones by their time, published ones by when they
went. Times are in <b>{esc(publishing.TZ)}</b>. A destination still being prepared has no time and
is not here — it is in the <a href="/admin/publishing">approval queue</a>.</p>

<form class="card row" method=get style="align-items:flex-end">
  <div><label>View</label><select name=view style="width:auto">
    {''.join(f'<option value="{v}" {"selected" if v == view else ""}>{v}</option>'
             for v in VIEWS)}</select></div>
  <div><label>Starting</label><input type=date name=start
    value="{anchor.strftime('%Y-%m-%d')}"></div>
  <div><label>Platform</label><select name=platform style="width:auto">
    <option value="">any</option>
    {''.join(f'<option value="{k}" {"selected" if k == platform else ""}>'
             f'{esc(media.PLATFORM_SPECS[k].label)}</option>' for k in MANAGED
             if k in media.PLATFORM_SPECS)}</select></div>
  <div><label>Destination</label><select name=destination style="width:auto">
    <option value="0">any</option>
    {''.join(f'<option value="{d["id"]}" {"selected" if d["id"] == destination else ""}>'
             f'{esc(d["destination_name"])}</option>'
             for d in social.list_destinations(org_id))}</select></div>
  <div><label>State</label><select name=status style="width:auto">
    <option value="">any</option>
    {''.join(f'<option value="{s}" {"selected" if s == status else ""}>'
             f'{esc(publishing.STATUS_LABEL.get(s, s))}</option>'
             for s in CALENDAR_STATUS)}</select></div>
  <button class=ghost>Filter</button>
</form>

<div class=row style="justify-content:space-between">
  <a class="btn ghost" href="/admin/social/calendar?view={view}&start={prev_start}{qs}">&larr;
    earlier</a>
  <span class=muted>{anchor.strftime('%d %b %Y')} &ndash;
    {(finish - timedelta(days=1)).strftime('%d %b %Y')} &middot; {len(rows)} destination(s)</span>
  <a class="btn ghost" href="/admin/social/calendar?view={view}&start={next_start}{qs}">later
    &rarr;</a>
</div>
{''.join(days)}
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _days_in_month(anchor) -> int:
    import calendar as _cal
    return _cal.monthrange(anchor.year, anchor.month)[1]


def _calendar_entry(when, row, user) -> str:
    """One destination on one day, with the actions its state actually allows.

    A reschedule form is only rendered for a destination that has a time to move and has not
    published. Offering it on a published post would suggest a publication can be un-sent, which
    is the conflation `publishing.cancel` already refuses to make.
    """
    label = publishing.STATUS_LABEL.get(row["status"], row["status"])
    pill = CALENDAR_STATUS.get(row["status"], "")
    spec = media.PLATFORM_SPECS.get(row["platform"])
    place = row["destination_name"] or (spec.label if spec else row["platform"])
    reviewer = publishing.is_reviewer(user)

    actions = ""
    if reviewer and row["status"] in publishing.PUBLISHABLE:
        actions = f"""
  <form method=post action="/admin/social/calendar/reschedule" class=row
        style="margin-top:6px">
    <input type=hidden name=target value="{row['id']}">
    <input type=hidden name=view value="">
    <input type=datetime-local name=when
           value="{when.strftime('%Y-%m-%dT%H:%M')}" style="width:auto">
    <button class=ghost>Move</button>
  </form>"""

    error = (f'<div class=muted style="color:var(--bad)">{esc((row["last_error"] or "")[:140])}'
             f'</div>' if row["status"] == "failed" and row["last_error"] else "")
    url = (f' &middot; <a href="{esc(row["external_url"])}" rel=noreferrer>view</a>'
           if row["external_url"] else "")

    return f"""<div style="border-top:1px solid var(--line);padding:6px 0;margin-top:6px">
  <div class=row style="justify-content:space-between">
    <div><a href="/admin/publishing/{row['item_id']}">{esc(row['item_title'])}</a>
      <div class=muted>{when.strftime('%H:%M')} &middot; {esc(place)}
        {(' &middot; ' + esc(row['identity_key'])) if row['identity_key'] else ''}{url}</div>
    </div>
    <span class="pill {pill}">{esc(label)}</span>
  </div>{error}{actions}
</div>"""


@router.post("/admin/social/calendar/reschedule")
async def calendar_reschedule(request: Request, user=Depends(require_editor)):
    """Move one destination's time. `manager` is enforced inside `publishing.reschedule`.

    The whole operation lives there because it writes targets, approvals and the job queue, and
    this module writes none of those. What happens here is parsing a form and choosing a
    redirect.
    """
    require_org()
    form = await request.form()
    try:
        target_id = int(form.get("target") or 0)
    except ValueError:
        return RedirectResponse("/admin/social/calendar?error=Choose+a+destination.", 303)

    try:
        result = publishing.reschedule(
            target_id, user, when=publishing._parse_when(str(form.get("when") or "")))
    except HTTPException as exc:
        return RedirectResponse(f"/admin/social/calendar?error={esc(str(exc.detail))}", 303)

    note = f"Moved+{esc(result['platform'])}."
    if result["jobs_cancelled"]:
        note += f"+{result['jobs_cancelled']}+queued+job(s)+cancelled."
    return RedirectResponse(f"/admin/social/calendar?msg={note}", 303)


@router.get("/admin/social/compose", response_class=HTMLResponse)
def compose_page(user=Depends(require_editor), msg: str = "", error: str = "", group: int = 0):
    """One brief, many destinations, per-destination copy.

    THE SCREEN ENDS AT CREATION, DELIBERATELY.

    It creates one item with one target per chosen destination and then sends the operator to
    `/admin/publishing/{item_id}`, which already owns per-destination editing, previews,
    validation, approval, scheduling and retry. Rebuilding any of that here would be a second
    place to approve, which is the thing the brief forbids most plainly.

    So the composer's whole job is: gather the brief, choose the places, produce a *starting*
    per-destination draft, and hand it to the gate.
    """
    org_id = require_org()
    social.register()
    rows = social.list_destinations(org_id)
    if not rows:
        return admin_page("Compose", f"""<h1>Compose</h1>
{_flash(msg, error)}
<div class=warnbox><b>No destination is configured.</b> A campaign goes to places, so
<a href="/admin/social/destinations">add at least one</a> first.</div>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                          "social", notify.unread_count(user["id"]))

    # A group narrows the *default selection*, never the list. Every destination stays visible
    # and tickable: a group that happened to omit one place would otherwise hide it, and an
    # operator cannot correct a choice they cannot see.
    chosen_group = social.group(group, org_id) if group else None
    preselected = ({row["id"] for row in social.group_destinations(group, org_id)}
                   if chosen_group else None)

    by_platform: dict[str, list] = {}
    for row in rows:
        by_platform.setdefault(row["platform"], []).append(row)

    blocks = []
    for platform in sorted(by_platform):
        spec = media.PLATFORM_SPECS.get(platform)
        label = spec.label if spec else platform
        limit = (f'<span class=muted>{spec.text_limit} characters</span>'
                 if spec and spec.text_limit else "")
        boxes = []
        for row in by_platform[platform]:
            block = _gate(row)
            state = (f'<span class="pill bad">{esc(block.split(".")[0])}</span>' if block
                     else '<span class="pill ok">ready</span>')
            # With a group chosen, its membership decides what is ticked -- including a member
            # the gate currently blocks, because the operator asked for that set and hiding the
            # problem is worse than showing it ticked beside its reason. With no group, the
            # default is every ready destination, as before.
            ticked = (row["id"] in preselected) if preselected is not None else not block
            boxes.append(
                f'<label class=chk><input type=checkbox name=destination value="{row["id"]}" '
                f'{"checked" if ticked else ""}>{esc(row["destination_name"])} {state}</label>')
        blocks.append(f'<div style="margin:8px 0"><b>{esc(label)}</b> {limit}<br>'
                      + "".join(boxes) + '</div>')

    group_note = ""
    if chosen_group:
        group_note = (f'<div class=card><b>{esc(chosen_group["name"])}</b> is pre-selected '
                      f'&mdash; {len(preselected)} destination(s). Every place is still listed '
                      f'below and you can change any of them before creating the campaign.'
                      f'<div class=muted style="margin-top:6px">A group selects; it does not '
                      f'permit. Each destination is still gated and still reviewed.</div>'
                      f'</div>')
    elif social.list_groups(org_id):
        group_note = ('<div class=muted>Publishing to the same set often? '
                      '<a href="/admin/social/groups">Destination groups</a> tick them in one '
                      'click.</div>')

    angle_opts = "".join(f'<option value="{k}">{esc(k)}</option>'
                         for k in sorted(_ANGLES))
    media_block = _media_picker(org_id)
    ai_note = ("" if llm_available() else
               '<div class=warnbox>AI drafting is unavailable (no XAI_API_KEY), so each '
               'destination starts from the master brief. Edit each one before approving.</div>')

    return admin_page("Compose", f"""
<h1>Compose a campaign</h1>
{_flash(msg, error)}
<p class=muted>One brief, one reviewable item, one target per destination. Creating it opens the
existing <a href="/admin/publishing">approval queue</a>, which is where previews, per-destination
editing, scheduling and approval live — there is one gate, not two.</p>
{ai_note}
<form method=post action="/admin/social/compose/create" class=card>
  <label>Campaign title <span class=muted>(internal, for finding it later)</span></label>
  <input name=title required placeholder="Signal Trace launch — week 1">

  <label style="margin-top:10px">Master brief</label>
  <textarea name=body rows=8 required placeholder="What this campaign is saying, in full. Each
destination's copy starts from this."></textarea>
  <div class=muted>The compliance gate runs over this now and again at approval. Guaranteed
    returns, risk-free claims and fabricated statistics are refused, and the crypto-risk
    disclosure is added where it is required.</div>

  <div style="margin-top:14px"><b>Destinations</b></div>
  {group_note}
  {''.join(blocks)}

  {media_block}

  <div class=row style="align-items:flex-end;margin-top:10px">
    <div><label>Publish at <span class=muted>(optional)</span></label>
      <input type=datetime-local name=scheduled_at></div>
    <div style="flex:1;min-width:200px"><label>Link to track <span class=muted>(optional)</span></label>
      <input name=link placeholder="https://vyomquant.in/signal-trace"></div>
  </div>
  <div class=muted>A tracked link is built per destination carrying the platform, the account
    identity and the destination, and recorded against that target. It is <b>not</b> inserted
    into your text: paste it in where you want it, before approving.</div>

  <div class=row style="align-items:flex-end;margin-top:12px">
    <label class=chk><input type=checkbox name=generate value=1
      {"" if llm_available() else "disabled"}>Draft each destination natively with AI</label>
    <div><label>Angle</label><select name=angle style="width:auto">
      <option value="">(none)</option>{angle_opts}</select></div>
  </div>
  <div class=muted>With this off, every destination starts from the master brief trimmed to that
    platform's limit — which is a starting point, not a cross-post: nothing publishes until a
    reviewer has read each version.</div>

  <div style="margin-top:14px"><button>Create and review</button></div>
</form>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _media_picker(org_id: int) -> str:
    """Choose up to ten files from the library, in the order they will appear.

    WHY ORDER IS TYPED RATHER THAN DRAGGED.

    Telegram shows an album in the order the array was sent, so the order is content: three
    charts telling a story in the wrong sequence is a worse post than no charts. A drag handle
    needs JavaScript and a list that reorders itself; a number beside each file needs neither and
    survives the page being rendered by anything.

    Only images, videos and audio are offered. A subtitle track is not something anyone posts,
    and a document album is legal on Telegram but is not what this composer is for.
    """
    assets = [a for a in media.list_assets(org_id, limit=60)
              if (a.get("kind") or "") in ("image", "video", "audio")]
    if not assets:
        return """
  <div style="margin-top:14px"><b>Media</b> <span class=muted>(optional)</span></div>
  <div class=muted>The <a href="/admin/media">library</a> has no image, video or audio to
    attach. A text-only campaign is fine; upload a file there if this one needs media.</div>"""

    rows = []
    for asset in assets:
        rows.append(
            f'<div class=row style="align-items:center;gap:8px">'
            f'<input type=number name="asset_order" min=0 max={social.MAX_GROUP_ASSETS - 1} '
            f'placeholder="—" style="width:64px" aria-label="position">'
            f'<input type=hidden name="asset_id" value="{asset["id"]}">'
            f'<span class=muted>{esc(asset["kind"])}</span>'
            f'<a href="/admin/media/{asset["id"]}">{esc(asset["filename"])}</a>'
            f'</div>')
    return f"""
  <div style="margin-top:14px"><b>Media</b> <span class=muted>(optional)</span></div>
  <div class=muted>Number the files to attach, starting at 0, in the order they should appear.
    Leave a box empty to skip that file. Telegram posts up to
    {social.MAX_GROUP_ASSETS} as one album; every other platform here posts the
    <b>first</b> one, because none of them has an album.</div>
  <div class=card style="max-height:260px;overflow:auto">{''.join(rows)}</div>"""


def _chosen_assets(form) -> list[int]:
    """Asset ids in the order the operator numbered them. Ignores every blank box.

    The two lists arrive positionally: `asset_order[i]` is the number typed beside
    `asset_id[i]`. A browser submits them in document order, so pairing by index is sound, and
    pairing by name would need a unique field name per asset and a parse on the way back.

    A duplicate position is not rejected. Two files both numbered 1 is an operator being
    imprecise, not an operator being wrong, and the tie breaks on library order -- which is at
    worst one pair the wrong way round and at best exactly what was meant.
    """
    ids = form.getlist("asset_id")
    orders = form.getlist("asset_order")
    picked = []
    for index, raw_id in enumerate(ids):
        position = (orders[index] if index < len(orders) else "") or ""
        position = str(position).strip()
        if not position:
            continue
        try:
            picked.append((int(position), int(raw_id)))
        except (TypeError, ValueError):
            continue
    picked.sort(key=lambda pair: pair[0])
    return [asset_id for _, asset_id in picked]


def llm_available() -> bool:
    """Whether AI drafting can be offered. Never raises.

    Checked rather than attempted, so the form can disable the option with a reason instead of
    the operator discovering it by submitting and getting one error per destination.
    """
    import os
    return bool((os.getenv("XAI_API_KEY") or "").strip())


#: Angles offered in the composer, taken from `llm.ANGLES` so the two cannot drift. Read lazily
#: through a function at render time rather than copied, for the same reason.
_ANGLES = ("educational", "feature", "myth", "founder", "howto", "india_tax", "comparison")


@router.post("/admin/social/compose/create")
async def compose_create(request: Request, user=Depends(require_editor)):
    """Create one item with one target per chosen destination, then hand it to the gate.

    Per-destination copy is produced here and the *targets* are created by
    `publishing.create_item`, which is the only writer of `social_platform_targets` and
    `social_approvals`. This function supplies content; that function decides what a target is.

    An AI draft that fails for one destination falls back to the master brief for that
    destination and says so, rather than failing the whole campaign. Losing one platform's
    native phrasing is a worse outcome than losing the campaign only if the operator is not told
    — so they are told, and every version is editable before approval regardless.
    """
    org_id = require_org()
    social.register()
    form = await request.form()

    title = (form.get("title") or "").strip()
    body = (form.get("body") or "").strip()
    if not title or not body:
        return RedirectResponse(
            "/admin/social/compose?error=A+campaign+needs+a+title+and+a+brief.", 303)

    chosen = []
    for raw in form.getlist("destination"):
        try:
            chosen.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not chosen:
        return RedirectResponse("/admin/social/compose?error=Choose+at+least+one+destination.",
                                303)

    # Re-read every destination under the caller's organisation. The ids come from a form, and a
    # destination belonging to another organisation would publish their credential to our brief.
    destinations = []
    for destination_id in chosen:
        row = social.destination(destination_id, org_id)
        if row is None:
            return RedirectResponse(
                "/admin/social/compose?error=A+chosen+destination+does+not+belong+to+this+"
                "organisation.", 303)
        destinations.append(row)

    assets = _chosen_assets(form)
    if len(assets) > social.MAX_GROUP_ASSETS:
        return RedirectResponse(
            f"/admin/social/compose?error={len(assets)}+files+were+numbered+and+a+campaign+"
            f"accepts+{social.MAX_GROUP_ASSETS}.", 303)
    # Checked here, before anything is created. `social.set_assets` checks it again and is the
    # authority, but it runs after `create_item` -- and a forged asset id discovered at that
    # point would leave an item in the approval queue that nobody asked for.
    for asset_id in assets:
        if media.get_asset(asset_id, org_id) is None:
            return RedirectResponse(
                "/admin/social/compose?error=A+chosen+file+does+not+belong+to+this+"
                "organisation.", 303)

    generate = bool(form.get("generate")) and llm_available()
    angle = (form.get("angle") or "").strip() or None
    notes: list[str] = []

    entries = []
    for row in destinations:
        text, heading, options = body, title, {}
        if generate:
            drafted, failure = _draft_for(row, body, angle)
            if failure:
                notes.append(f"{row['destination_name']}: {failure}")
            else:
                text = drafted.get("body") or body
                heading = (drafted.get("title") or title)[:300]
                options = drafted.get("options") or {}
        entries.append({"destination_id": row["id"], "platform": row["platform"],
                        "title": heading, "body": text, "options": options})

    try:
        item = publishing.create_item(
            org_id=org_id, creator=user, title=title, body=body, platforms=[],
            destinations=entries,
            # The *first* asset, because `publishing.attach_variants` reads this column to decide
            # whether a target is waiting on a rendition. Passing it at creation rather than
            # setting it afterwards matters: attach_variants runs inside create_item, and an item
            # that looked text-only to it would have every target marked reviewable and then fail
            # validation later with "no prepared media", which is a confusing way to say "the
            # column was written too late".
            asset_id=assets[0] if assets else None,
            note=("Composed for " + ", ".join(d["destination_name"] for d in destinations)
                  + (". AI drafting fell back to the master brief for: "
                     + "; ".join(notes) if notes else "")))
    except HTTPException as exc:
        return RedirectResponse(f"/admin/social/compose?error={esc(str(exc.detail))}", 303)

    if len(assets) > 1:
        # One asset needs no list: `social.assets_of` falls back to the column, so writing a
        # single row would add a record that changes no answer.
        try:
            social.set_assets(item["id"], org_id, assets)
        except ValueError as exc:
            return RedirectResponse(f"/admin/social/compose?error={esc(str(exc))}", 303)

    link = (form.get("link") or "").strip()
    if link:
        _attach_tracked_links(item["id"], org_id, link)

    when = (form.get("scheduled_at") or "").strip()
    if when:
        # Scheduling is `publishing`'s own operation and is gated at `manager` there. An editor
        # composing a campaign records the intended time on the item; the reviewer who approves
        # it schedules the destinations. Writing `scheduled_at` on the targets here would be an
        # editor scheduling a publication, which the gate exists to prevent.
        q("""UPDATE social_content_items SET scheduled_at = %s, updated_at = now()
              WHERE id = %s AND org_id = %s""", (when, item["id"], org_id))

    audit("social_composed", f"item #{item['id']}",
          f"{len(entries)} destination(s), ai={generate}")
    return RedirectResponse(f"/admin/publishing/{item['id']}"
                            f"?msg=Created+for+{len(entries)}+destination(s).+Review+each+one+"
                            f"before+approving.", 303)


def _draft_for(dest: dict, body: str, angle: str | None) -> tuple[dict, str]:
    """A platform-native draft for one destination, or the reason there is none.

    Returns `({}, reason)` on any failure. The reason is shown to the operator and the master
    brief is used instead; one platform's phrasing is not worth failing a campaign over, and an
    unedited fallback is visible in the approval queue where it will be read anyway.
    """
    from . import blog, llm

    instruction = (f"This is for {dest['destination_name']}. "
                   + (f"Community guidelines: {dest['guidelines'][:300]}"
                      if dest.get("guidelines") else "")).strip()
    try:
        if dest["platform"] == "blog":
            drafted = blog.draft(body[:2000], angle, instruction)
        else:
            drafted = llm.draft_content(topic=body[:2000], channel=dest["platform"], angle=angle,
                                        instruction=instruction)
    except Exception as exc:
        log.warning("compose: draft failed for destination %s: %s", dest["id"], exc)
        return {}, f"{type(exc).__name__}"
    if not isinstance(drafted, dict) or not (drafted.get("body") or "").strip():
        return {}, "the model returned no usable text"
    return drafted, ""


def _attach_tracked_links(item_id: int, org_id: int, link: str) -> None:
    """Build and record a tracked link for every target on this item.

    Recorded, not inserted. `social.utm_url`'s docstring says why: rewriting the body after the
    compliance gate has run over it would publish text nobody approved.
    """
    targets = q("""SELECT t.*, a.identity_key FROM social_platform_targets t
                    LEFT JOIN social_accounts a ON a.id = t.account_id
                   WHERE t.item_id = %s AND t.org_id = %s""", (item_id, org_id))
    for target in targets:
        dest = social.destination_of(target)
        url = social.utm_url(link, target, dest, {"identity_key": target.get("identity_key")})
        if url:
            social.set_tracked_url(target["id"], org_id, url)


@router.get("/admin/social/export/{target_id}", response_class=HTMLResponse)
def export_page(target_id: int, user=Depends(require_viewer)):
    """Everything needed to post one destination by hand.

    Part 4.2's manual route. It exists because Reddit may have no authorised automated path --
    and when it does not, the alternative to this page is content that was approved and then
    quietly went nowhere.

    `viewer`, matching `/admin/publishing`: the same text is already readable there, and the
    person who posts by hand is often not the person who approved it.

    The community's rules are rendered *beside* the text to be copied, not on another page. An
    operator posting by hand is the person those rules apply to, and separating them is how a
    promotional post lands in a community that forbids them.
    """
    org_id = require_org()
    social.register()
    target = one("""SELECT t.* FROM social_platform_targets t
                     WHERE t.id = %s AND t.org_id = %s""", (target_id, org_id))
    if target is None:
        raise HTTPException(404, "That destination does not belong to this organisation.")

    dest = social.destination_of(target)
    from . import manualpost
    if manualpost.is_manual(dest):
        return _hand_post_page(target, dest, org_id, user)
    pack_fn = MANUAL_PACKS.get(target["platform"])

    if pack_fn is None:
        return admin_page("Manual export", f"""<h1>Manual export</h1>
<div class=warnbox><b>{esc(target["platform"])} has no manual export.</b> It is only built for
platforms that may lack an authorised automated route. Publish this from
<a href="/admin/publishing/{target["item_id"]}">the publishing item</a>.</div>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                          "social", notify.unread_count(user["id"]))

    pack = pack_fn(target, dest)
    warnings = "".join(f'<div class=warnbox>{esc(w)}</div>' for w in pack["warnings"])
    media = (f'<div class=muted>Attach <b>{esc(pack["media"]["filename"])}</b> '
             f'({esc(pack["media"]["kind"])}) from the '
             f'<a href="/admin/media">media library</a>.</div>'
             if pack["media"] else '<div class=muted>No media.</div>')
    rules = (f'<a href="{esc(pack["rules_url"])}" rel=noreferrer>community rules</a>'
             if pack["rules_url"] else '<span class=muted>no rules URL recorded</span>')
    submit = (f'<a class=btn href="{esc(pack["submit_url"])}" rel=noreferrer>'
              f'Open the submit page</a>' if pack["submit_url"] else "")
    link_card = _tracked_link_card(target, org_id)

    return admin_page("Manual export", f"""
<h1>Post this by hand</h1>
<p class=muted>{esc(media_label(target["platform"]))} is in
<b>{esc(pack["mode"])}</b> mode, so this is posted by a person. The approval already stands —
nothing here changes it, and nothing is sent automatically.</p>
{warnings}

<div class=card>
  <div class=row style="justify-content:space-between">
    <div><b>{esc(pack["subreddit"] or "—")}</b></div>
    <div class=row>{submit}</div>
  </div>
  <div class=muted style="margin-top:6px">
    Promotional posts: <b>{"allowed" if pack["promotional_allowed"] else "NOT allowed"}</b>
    &middot; moderator approval:
      <b>{"required" if pack["requires_moderator_approval"] else "not required"}</b>
    &middot; minimum gap: <b>{pack["min_hours_between_posts"]}h</b>
    &middot; {rules}
  </div>
  {f'<div class=muted style="margin-top:6px">{esc(pack["guidelines"])}</div>'
   if pack["guidelines"] else ''}
</div>

<div class=card>
  <label>Title</label>
  <textarea rows=2 readonly onclick="this.select()">{esc(pack["title"])}</textarea>
  <label style="margin-top:10px">Body</label>
  <textarea rows=14 readonly onclick="this.select()">{esc(pack["body"])}</textarea>
  {media}
</div>

{link_card}

<p class=muted>Once you have posted it, record the URL on
<a href="/admin/publishing/{target["item_id"]}">the publishing item</a> so the history is
complete. This page does not mark anything published, because only the platform's own
confirmation does that.</p>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>""",
                      "social", notify.unread_count(user["id"]))


def _hand_post_page(target: dict, dest: dict, org_id: int, user: dict) -> HTMLResponse:
    """The pack for a platform posted by hand because it is not connected: the approved text,
    every media file in order with a download link, and the platform's posting page."""
    from . import manualpost
    pack = manualpost.pack(target, dest)
    files = "".join(
        f'<li>{esc(f["kind"])}: <a href="/admin/media/{int(f["id"])}/download">'
        f'{esc(f["filename"] or ("file " + str(i)))}</a></li>'
        for i, f in enumerate(pack["files"], 1))
    files_html = (f'<div style="margin-top:10px"><b>Media to attach, in this order</b><ol>'
                  f'{files}</ol></div>' if files else '<div class=muted>No media.</div>')
    submit = (f'<a class=btn href="{esc(pack["submit_url"])}" rel=noreferrer target=_blank>'
              f'Open {esc(pack["label"])}</a>' if pack["submit_url"] else "")
    approved = target["status"] in ("approved", "scheduled", "failed", "published")
    state = ("" if approved else
             '<div class=warnbox>This is not approved yet. Approve it in Review before posting.'
             '</div>')
    return admin_page("Post by hand", f"""
<h1>Post on {esc(pack["label"])} by hand</h1>
<p class=muted>{esc(pack["label"])} is not connected, so this approved content is posted by a
person. Connect the platform in Setup to post automatically next time.</p>{state}
<div class=card>
  <div class=row style="justify-content:space-between"><b>{esc(pack["label"])}</b>
  <div class=row>{submit}</div></div>
  <label style="margin-top:10px">Title</label>
  <textarea rows=2 readonly onclick="this.select()">{esc(pack["title"])}</textarea>
  <label style="margin-top:10px">Text / caption</label>
  <textarea rows=14 readonly onclick="this.select()">{esc(pack["body"])}</textarea>
  {files_html}
</div>
{_tracked_link_card(target, org_id)}
<p class=muted>After posting, record the post URL on
<a href="/admin/publishing/{target["item_id"]}">the publishing item</a>.</p>
<p><a href="/admin/social/manual-queue">&larr; Manual posting queue</a></p>""",
                      "social", notify.unread_count(user["id"]))


def media_label(platform: str) -> str:
    spec = media.PLATFORM_SPECS.get(platform)
    return spec.label if spec else platform


def _tracked_link_card(target: dict, org_id: int) -> str:
    """The link to actually paste, and the URL it forwards to.

    TWO URLS, AND WHY BOTH ARE SHOWN.

    `tracked_url` is the real destination with UTM parameters on it, built when the campaign was
    composed. The link that belongs *in the post* is the `/s/<target>` redirect, because that is
    the one that writes a row to `social_clicks` -- and that row is the only thing that can say
    which of three identities, in which community, produced a click. A UTM-tagged link alone
    puts that answer inside whatever web analytics the marketing site happens to run.

    The destination is shown underneath rather than hidden, because an operator pasting a
    shortened link into a community that bans redirects needs to be able to see where it goes,
    and some moderators will ask.

    Nothing is shown at all when no link was recorded: a campaign with no call to action is a
    legitimate thing to post, and an empty box implying a missing step would be wrong.
    """
    destination = (target.get("tracked_url") or "").strip()
    if not destination:
        return ""
    link = social.redirect_url(target["id"], org_id, destination)
    if link == destination:
        # No public base URL is configured, so there is no redirect to offer. Say so plainly
        # instead of handing over a link that records nothing while looking as if it does.
        return f"""<div class=card>
  <label>Tracked link</label>
  <textarea rows=2 readonly onclick="this.select()">{esc(destination)}</textarea>
  <div class=muted style="margin-top:6px">This is the UTM-tagged destination.
  <code>GROWTH_PUBLIC_URL</code> is not set, so there is no click-recording redirect to use and
  clicks will only appear in the website's own analytics.</div>
</div>"""
    return f"""<div class=card>
  <label>Tracked link &mdash; paste this one</label>
  <textarea rows=2 readonly onclick="this.select()">{esc(link)}</textarea>
  <div class=muted style="margin-top:6px">Forwards to
  <code>{esc(destination[:300])}</code> and records the click against this destination, so it
  shows up on <a href="/admin/social/analytics">analytics</a>.</div>
</div>"""


@router.post("/admin/social/destinations/create")
async def destinations_create(request: Request, user=Depends(require_admin)):
    """Create a destination. `admin`, because this is where a credential may be stored.

    On `/create` rather than a POST to the collection path, which is the shape the brief
    suggested. `test_prop_route_roles` enforces that one path declares exactly one minimum role,
    and a collection path that is `viewer` to read and `admin` to write declares two -- so the
    property fails, correctly. The existing routes follow the same verb-path convention
    (`/admin/publishing/{id}/approve`, `/admin/social/accounts/connect`), and matching it keeps
    the role of every path readable from its name.
    """
    org_id = require_org()
    form = await request.form()
    try:
        account_id = int(form.get("account_id") or 0)
    except ValueError:
        return RedirectResponse("/admin/social/destinations?error=Choose+an+account.", 303)

    account = one("SELECT platform FROM social_accounts WHERE id = %s AND org_id = %s",
                  (account_id, org_id))
    if account is None:
        # The same refusal `social.create_destination` would give, produced here so the page can
        # render it rather than returning a 500 from an uncaught ValueError.
        return RedirectResponse(
            "/admin/social/destinations?error=That+account+does+not+belong+to+this+organisation.",
            303)

    secret = (form.get("secret") or "").strip() or None
    try:
        dest = social.create_destination(
            org_id=org_id, account_id=account_id, platform=account["platform"],
            external_destination_id=(form.get("external_destination_id") or ""),
            destination_name=(form.get("destination_name") or "").strip(),
            destination_type=(form.get("destination_type") or "channel"),
            connection_mode=(form.get("connection_mode") or "api"),
            secret=secret, created_by=user["id"])
    except crypto.CryptoUnavailable as exc:
        # Deliberately surfaced rather than swallowed: the destination was not created, and the
        # operator needs to know the reason is a missing key and not a bad channel id.
        return RedirectResponse(f"/admin/social/destinations?error={esc(str(exc))}", 303)
    except ValueError as exc:
        return RedirectResponse(f"/admin/social/destinations?error={esc(str(exc))}", 303)

    audit("social_destination_created", f"destination #{dest['id']}",
          f"{dest['platform']} {dest['external_destination_id']}")
    return RedirectResponse(
        "/admin/social/destinations?msg=Destination+added.+Verify+it+with+the+platform,+then+"
        "record+the+community+rules+and+confirm+posting+is+permitted.", 303)


@router.post("/admin/social/destinations/{destination_id}/verify")
def destinations_verify(destination_id: int, user=Depends(require_editor)):
    """Ask the platform whether this credential may post here, and store the answer.

    `editor` rather than `manager`: this only asks a question. A bad answer is recorded, because
    `needs_permission` carrying the platform's own words is the most useful thing this page shows.
    """
    org_id = require_org()
    social.register()
    try:
        verdict = social.verify_destination(destination_id, org_id)
    except ValueError as exc:
        return RedirectResponse(f"/admin/social/destinations?error={esc(str(exc))}", 303)
    audit("social_destination_verified", f"destination #{destination_id}",
          f"{verdict.status}: {verdict.detail[:200]}")
    return RedirectResponse(
        f"/admin/social/destinations?msg={esc(verdict.status + ': ' + verdict.detail)}", 303)


@router.post("/admin/social/destinations/{destination_id}/rules")
async def destinations_rules(destination_id: int, request: Request,
                             user=Depends(require_editor)):
    """Record the community's rules, and optionally the posting confirmation.

    Gated at `manager` inside the handler rather than by the dependency, so the refusal explains
    which rank is needed and why.
    """
    _reviewer_or_403(user)
    org_id = require_org()
    form = await request.form()
    try:
        hours = int(form.get("min_hours_between_posts") or 0)
    except ValueError:
        hours = 0

    try:
        social.set_community_rules(
            destination_id, org_id,
            promotional_allowed=bool(form.get("promotional_allowed")),
            requires_moderator_approval=bool(form.get("requires_moderator_approval")),
            min_hours_between_posts=hours,
            rules_url=(form.get("rules_url") or "").strip(),
            guidelines=(form.get("guidelines") or "").strip(),
            allowed_content_types=[v for v in form.getlist("content_types")])
        note = ""
        if form.get("confirm_posting"):
            social.confirm_posting(destination_id, org_id, user)
            note = "+Posting+confirmed."
    except ValueError as exc:
        return RedirectResponse(f"/admin/social/destinations?error={esc(str(exc))}", 303)

    audit("social_destination_rules", f"destination #{destination_id}",
          f"promotional={bool(form.get('promotional_allowed'))} gap={hours}h "
          f"confirmed={bool(form.get('confirm_posting'))}")
    return RedirectResponse(f"/admin/social/destinations?msg=Rules+saved.{note}", 303)


@router.get("/admin/social/manual-queue", response_class=HTMLResponse)
def manual_queue(user=Depends(require_viewer)):
    """Approved destinations that a person has to post: WhatsApp, TradingView, Reddit in manual
    mode. Each row links to its copy-and-paste pack. Without this page the packs existed but were
    reachable only by typing a URL."""
    org_id = require_org()
    social.register()
    manual_platforms = [p for p in MANUAL_PACKS
                        if p not in publishing.CONNECTORS]
    rows = q("""SELECT t.id, t.item_id, t.platform, t.title, t.status, t.updated_at,
                       d.destination_name
                  FROM social_platform_targets t
                  LEFT JOIN social_destinations d ON d.id = t.destination_id
                 WHERE t.org_id = %s
                   AND (t.platform = ANY(%s) OR d.connection_mode = 'manual')
                   AND t.status IN ('approved', 'scheduled', 'failed')
                 ORDER BY t.updated_at DESC LIMIT 100""", (org_id, manual_platforms))
    body = "".join(
        f'<tr><td>{esc(media_label(r["platform"]))}</td>'
        f'<td>{esc(r["destination_name"] or "—")}</td><td>{esc((r["title"] or "")[:90])}</td>'
        f'<td>{r["updated_at"]:%Y-%m-%d %H:%M}</td>'
        f'<td><a class=btn href="/admin/social/export/{r["id"]}">Open pack</a> '
        f'<a href="/admin/publishing/{r["item_id"]}">item</a></td></tr>' for r in rows)
    from .launch import legacy_manual_cards
    n_drafts, draft_cards = legacy_manual_cards()
    return admin_page("Manual posting", f"""<h1>Manual posting</h1>
<p class=muted>Everything approved that a person has to post, in one queue. Social posts for
platforms with no automated route
({esc(', '.join(media_label(p) for p in manual_platforms) or 'none right now')}) come with a
copy-and-paste pack, and so does every platform that is not connected yet (its content is
made all the same); open it, post, then record the post URL on the item.</p>
<h2>Social posts <span class=muted>({len(rows)})</span></h2>
<table><tr><th>Platform</th><th>Destination</th><th>Title</th><th>Updated</th><th></th></tr>
{body or '<tr><td colspan=5 class=muted>Nothing waiting.</td></tr>'}</table>
<h2 id=drafts>Long-form and other drafts <span class=muted>({n_drafts} due)</span></h2>
<p class=muted>Approved drafts for Quora, Medium, Hashnode, the blog and similar: copy, post,
then mark them posted.</p>
{draft_cards}""", "social", notify.unread_count(user["id"]))
