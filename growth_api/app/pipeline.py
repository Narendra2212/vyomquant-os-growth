"""The content pipeline: one guided place from setup to published post.

Five steps, in the order work actually flows:

  1. Setup    connect every platform, the AI model and the video engine -- keys entered here
  2. Create   generate posts, carousels and narrated videos now, or on a schedule
  3. Review   everything waits for approval (the compliance gate runs first)
  4. Publish  approved items go out automatically; WhatsApp/TradingView/Reddit-manual are queued
  5. Results  what went out, where, and the links

This module owns no new workflow. Each step is a view over the systems that already do the work
(settings, social destinations, autopilot, the video pipeline, publishing approvals), so the
detailed pages stay where they are and are linked from the step that uses them.
"""
from __future__ import annotations

import logging
import os
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import (autopilot, crypto, llm, manualpost, media, notify, publishing, settings, social,
               socialui)
from .auth import ROLE_RANK, audit
from .common import require_admin, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter()

#: How a quick-connected destination is recorded on each platform: (type, route).
QUICK_DEFAULTS = {
    "youtube": ("channel", "api"), "instagram": ("profile", "api"),
    "facebook": ("channel", "api"), "threads": ("profile", "api"),
    "linkedin": ("profile", "api"), "x": ("profile", "api"),
    "telegram": ("channel", "bot"), "discord": ("channel", "webhook"),
    "reddit": ("subreddit", "api"), "bluesky": ("profile", "api"),
    "mastodon": ("profile", "api"), "devto": ("profile", "api"),
    "blog": ("profile", "api"),
    "whatsapp": ("channel", "manual"), "tradingview": ("profile", "manual"),
    "tiktok": ("profile", "api"), "pinterest": ("channel", "api"),
}

FORMATS = (("text", "Text posts", "One post written for each platform's own style and limits, "
                                   "compliance-checked."),
           ("carousel", "Carousel", "7-9 designed slides (cover, points, checklists, big numbers, "
                                    "charts, quotes, call to action) plus a caption, for "
                                    "Instagram, LinkedIn, Facebook, Threads, TikTok photos, "
                                    "Pinterest and more."),
           ("video", "Video", "A narrated video built scene by scene: motion graphics, real "
                              "product screens and self-hosted AI footage, with word-by-word "
                              "captions. The long cut goes to YouTube; the vertical cut to "
                              "Shorts, Reels and TikTok."))

PENDING_TARGET = ("awaiting_review", "changes_requested", "draft")


def _is_admin(user) -> bool:
    return ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["admin"]


def _platform_label(key: str) -> str:
    spec = media.PLATFORM_SPECS.get(key)
    return spec.label if spec else key


def _flash(msg: str, error: str) -> str:
    return ((f'<div class=warnbox><b>{esc(error)}</b></div>' if error else "")
            + (f'<div class=card style="padding:8px 12px">{esc(msg)}</div>' if msg else ""))


def _counts(org_id: int) -> dict:
    row = one(f"""SELECT
        count(*) FILTER (WHERE status IN {PENDING_TARGET!r}) AS review,
        count(*) FILTER (WHERE status IN ('approved','scheduled','publishing')) AS publish,
        count(*) FILTER (WHERE status = 'failed') AS failed
      FROM social_platform_targets WHERE org_id = %s""", (org_id,)) or {}
    return {"review": row.get("review") or 0,
            "publish": (row.get("publish") or 0) + (row.get("failed") or 0)}

#: Shared look for the Overview, Review, Publish and Results pages: KPI tiles, an attention
#: list, status chips, review cards and a dated timeline.
PIPE_CSS = """
.pipe .pill{white-space:nowrap}.pipe form label:not(.chk){display:block;margin-bottom:2px}
.pipe details>summary{cursor:pointer}
.pipe .lede{color:var(--muted);max-width:780px;margin:-4px 0 18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:0 0 22px}
.kpi{display:block;background:var(--panel);border:1px solid var(--line);border-radius:var(--radius,14px);
     padding:14px 16px;color:var(--text);box-shadow:var(--shadow);transition:border-color .12s}
a.kpi:hover{border-color:var(--accent);text-decoration:none}
.kpi b{display:block;font-size:30px;font-weight:750;line-height:1.1;letter-spacing:-.02em}
.kpi span{color:var(--muted);font-size:13px}
.kpi.hot{border-color:color-mix(in srgb,var(--accent) 55%,var(--line))}.kpi.hot b{color:var(--accent)}
.kpi.bad{border-color:color-mix(in srgb,var(--bad) 45%,var(--line))}.kpi.bad b{color:var(--bad)}
.sec{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin:22px 0 10px}
.sec h2,.sec h3{margin:0}.sec a{font-size:14px;font-weight:600}
.attn{display:flex;flex-direction:column;gap:8px;margin-bottom:8px}
.attn a{display:flex;align-items:center;gap:12px;padding:11px 14px;border:1px solid var(--line);
        border-radius:12px;background:var(--panel);color:var(--text)}
.attn a:hover{border-color:var(--accent);text-decoration:none}
.attn .go{margin-left:auto;color:var(--accent);font-weight:600;white-space:nowrap}
.attn .ok{padding:11px 14px;border-radius:12px;color:var(--ok);font-weight:600;
          background:color-mix(in srgb,var(--ok) 9%,var(--panel))}
.dot{width:9px;height:9px;border-radius:50%;background:var(--line);flex:none;display:inline-block}
.dot.ok{background:var(--ok)}.dot.warn{background:var(--warn)}.dot.bad{background:var(--bad)}
.dot.man{background:var(--muted)}
.chips{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:8px}
.chipc{display:flex;align-items:center;gap:9px;padding:9px 12px;border:1px solid var(--line);
       border-radius:10px;background:var(--panel);color:var(--text);font-size:14px;min-width:0}
a.chipc:hover{border-color:var(--accent);text-decoration:none}
.chipc em{font-style:normal;margin-left:auto;color:var(--muted);font-size:12px;white-space:nowrap}
.chipc .nm{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.grid2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.6fr);gap:16px;align-items:start}
@media (max-width:980px){.grid2{grid-template-columns:minmax(0,1fr)}}
.eng{display:flex;flex-direction:column;gap:2px}
.eng div{display:flex;align-items:center;gap:10px;padding:8px 2px;border-bottom:1px solid var(--line)}
.eng div:last-child{border-bottom:0}.eng em{margin-left:auto;font-style:normal;color:var(--muted);font-size:13px}
.qgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px}
.qcard{display:flex;flex-direction:column;gap:8px;background:var(--panel);border:1px solid var(--line);
       border-radius:var(--radius,14px);padding:14px;box-shadow:var(--shadow)}
.qcard .media{min-height:64px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:8px;
              border-radius:10px;background:var(--chip)}
.qcard .media.none{justify-content:center;color:var(--muted);font-size:13px}
.qcard .t{font-weight:650;color:var(--text);line-height:1.35}
.qcard .meta{display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:13px;color:var(--muted)}
.qcard .act{margin-top:auto;display:flex;gap:8px;align-items:center}
.tl{display:flex;flex-direction:column;border:1px solid var(--line);border-radius:var(--radius,14px);
    background:var(--panel);overflow:hidden}
.tl .day{padding:7px 14px;font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;
         color:var(--muted);background:var(--chip)}
.tl .ev{display:flex;align-items:center;gap:12px;padding:10px 14px;border-top:1px solid var(--line);min-width:0}
.tl .ev .tm{width:74px;flex:none;font-variant-numeric:tabular-nums;color:var(--muted);font-size:13px}
.tl .ev .it{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tl .ev .end{margin-left:auto;white-space:nowrap;font-size:13px}
.failc{border-left:3px solid var(--bad)}
.failc .err{font-family:ui-monospace,Menlo,monospace;font-size:12.5px;color:var(--muted);
            white-space:pre-wrap;overflow-wrap:anywhere;margin:6px 0 0}
.bars{display:flex;flex-direction:column;gap:9px}
.bars div{display:grid;grid-template-columns:150px minmax(0,1fr) 44px;gap:10px;align-items:center;font-size:14px}
.bars i{display:block;height:10px;border-radius:6px;background:var(--accent);min-width:4px}
.bars b{text-align:right;font-variant-numeric:tabular-nums}
"""


def _short(label: str) -> str:
    """'YouTube (videos and Shorts)' -> 'YouTube': the chips have room for the name only."""
    return label.split(" (")[0]


def _kpi(n, label: str, href: str = "", tone: str = "") -> str:
    tag = f'a href="{href}"' if href else "div"
    end = "a" if href else "div"
    return f'<{tag} class="kpi {tone}"><b>{n}</b><span>{esc(label)}</span></{end}>'


def _when(ts) -> str:
    return ts.strftime("%d %b %H:%M") if ts else ""



def _page(title: str, active: str, body: str, user, org_id: int) -> str:
    """A pipeline page. The stage bar and tabs come from workspace via admin_page."""
    style = "<style>" + PIPE_CSS + "</style>"
    body = f"{style}<h1>{esc(title)}</h1><div class=pipe>{body}</div>"
    return admin_page(title, body, active, notify.unread_count(user["id"]))


def _pill(ok: bool, yes: str = "ready", no: str = "not ready") -> str:
    return f"<span class='pill {'ok' if ok else 'bad'}'>{esc(yes if ok else no)}</span>"


# =============================================================================== overview

def _readiness(key: str) -> social.Readiness:
    social.register()
    try:
        return social.readiness(key)
    except Exception as exc:  # noqa: BLE001
        return social.Readiness(ok=False, detail=str(exc))


def platform_states(org_id: int) -> list[dict]:
    """One row per platform: configured?, destinations, ready-to-post destinations.

    Post-by-hand destinations (manualpost) are left out: they exist so content is made for an
    unconnected platform, and counting them would show that platform as connected."""
    dests = [d for d in social.list_destinations(org_id) if d["connection_mode"] != "manual"]
    out = []
    for section in settings.SECTIONS:
        if section.group != "platform":
            continue
        ready = _readiness(section.provider)
        mine = [d for d in dests if d["platform"] == section.provider]
        usable = [d for d in mine if d["status"] in social.PUBLISHABLE_STATUS
                  and not social.destination_block(
                      d, promotional=social.needs_promotional_clearance(d["platform"]))]
        manual = ready.mode == "manual" or section.provider in autopilot.MANUAL_PLATFORMS
        out.append({"key": section.provider, "label": section.title, "ready": ready.ok,
                    "manual": manual, "detail": ready.detail, "destinations": mine,
                    "usable": usable})
    return out


@router.get("/admin/pipeline", response_class=HTMLResponse)
def pipeline_home(user=Depends(require_viewer)):
    org_id = require_org()
    engine = settings.video_engine()
    ai_ok = bool(os.environ.get("XAI_API_KEY", "").strip())
    states = platform_states(org_id)
    live = [s for s in states if (s["ready"] or s["manual"]) and s["usable"]]
    counts = _counts(org_id)

    todo = []
    if not crypto.available():
        todo.append(("Setup", "Set SOCIAL_SECRET_KEY on the server once, so keys can be saved "
                              "encrypted from this UI.", "/admin/pipeline/setup#foundation"))
    if not ai_ok:
        todo.append(("Setup", "Add the xAI API key — nothing can be written without it.",
                     "/admin/pipeline/setup#sec-ai"))
    if not engine["can_render"]:
        todo.append(("Setup", "Start the media worker — videos and carousels render there.",
                     "/admin/pipeline/setup#video-engine"))
    if not live:
        todo.append(("Setup", "Connect at least one platform and add a destination.",
                     "/admin/pipeline/setup#platforms"))
    if counts["review"]:
        todo.append(("Review", f"{counts['review']} post(s) are waiting for approval.",
                     "/admin/pipeline/review"))
    drafts_waiting = one("SELECT count(*) AS n FROM drafts WHERE status = 'pending'")["n"]
    if drafts_waiting:
        todo.append(("Review", f"{drafts_waiting} email/outreach/long-form draft(s) are waiting.",
                     "/admin/pipeline/review#drafts"))
    failed = one("""SELECT count(*) AS n FROM social_platform_targets
                     WHERE org_id = %s AND status = 'failed'""", (org_id,))["n"]
    if failed:
        todo.append(("Publish", f"{failed} post(s) failed to publish.",
                     "/admin/pipeline/publish#failed"))
    todo_html = "<div class=attn>" + ("".join(
        f'<a href="{href}"><span class="pill {"bad" if step == "Publish" else ""}">'
        f'{esc(step)}</span><span>{esc(text)}</span><span class=go>Fix →</span></a>'
        for step, text, href in todo) or
        '<div class=ok>✓ Nothing is blocking the pipeline.</div>') + "</div>"

    published_7d = one("""SELECT count(*) AS n FROM social_platform_targets
                           WHERE org_id = %s AND status = 'published'
                             AND published_at > now() - interval '7 days'""", (org_id,))["n"]
    waiting = counts["review"] + drafts_waiting
    kpis = ("<div class=kpis>"
            + _kpi(waiting, "waiting for review", "/admin/pipeline/review",
                   "hot" if waiting else "")
            + _kpi(counts["publish"] - failed, "approved, going out", "/admin/pipeline/publish")
            + _kpi(published_7d, "published in 7 days", "/admin/pipeline/results")
            + _kpi(failed, "failed to publish", "/admin/pipeline/publish#failed",
                   "bad" if failed else "")
            + "</div>")

    def engine_row(name: str, ok: bool, yes: str, no: str, tone_off: str = "bad") -> str:
        return (f"<div><span class='dot {'ok' if ok else tone_off}'></span>{esc(name)}"
                f"<em>{esc(yes if ok else no)}</em></div>")

    engines = ("<div class=eng>"
               + engine_row("AI writing (xAI)", ai_ok, "ready", "no key")
               + engine_row("Video engine", engine["can_render"],
                            "online (" + engine["where"] + ")", "offline")
               + engine_row("Encrypted key storage", crypto.available(), "ready", "no key")
               + engine_row("Scheduled autopilot", autopilot.enabled(), "on", "off", "")
               + "</div>")

    def chip(st: dict) -> str:
        if st["manual"]:
            dot, note = "man", "manual"
        elif st["ready"] and st["usable"]:
            dot, note = "ok", f"{len(st['usable'])} ready"
        elif st["ready"]:
            dot, note = "warn", "no destination"
        else:
            dot, note = "", "not set up"
        return (f"<a class=chipc href='/admin/pipeline/setup#sec-{esc(st['key'])}' "
                f"title='{esc(st['label'])}: {len(st['usable'])} / {len(st['destinations'])} "
                f"destinations ready'><span class='dot {dot}'></span>"
                f"<span class=nm>{esc(_short(st['label']))}</span><em>{note}</em></a>")

    on = [st for st in states if (st["ready"] and st["usable"])]
    rest = [st for st in states if st not in on]
    platforms = ("<div class=chips>" + "".join(chip(st) for st in on + rest) + "</div>")
    body = f"""
<p class=lede>One flow from idea to published post: generate text, carousels and narrated videos,
review them, and let them publish to every connected platform. WhatsApp Channels and TradingView
have no posting API, so they land in a one-click manual queue.</p>
{kpis}
<div class=sec><h2>What needs attention</h2></div>{todo_html}
{socialui._blocked_card(socialui.held_by_rule(org_id))}
<div class=grid2 style="margin-top:20px">
<div class=card><div class=sec style="margin-top:0"><h3>Engines</h3>
<a href="/admin/pipeline/setup">Setup →</a></div>{engines}
<p style="margin:16px 0 0"><a class="btn big" href="/admin/pipeline/create">Create content now →</a></p></div>
<div class=card><div class=sec style="margin-top:0"><h3>Platforms
<span class=muted style="font-weight:500">({len(on)} live of {len(states)})</span></h3>
<a href="/admin/pipeline/setup#platforms">Connect →</a></div>{platforms}</div>
</div>"""
    return _page("Content pipeline", "", body, user, org_id)


# =============================================================================== 1. setup

def _field_input(fld: settings.Field, st: dict, disabled: str) -> str:
    name = esc(fld.name)
    if fld.kind == "flag":
        value = st["value"] if st["is_set"] else fld.default
        checked = " checked" if str(value).lower() in ("1", "true", "yes", "on") else ""
        return (f'<input type=hidden name="{name}" value="false">'
                f'<label class=chk><input type=checkbox name="{name}" value="true"{checked}'
                f'{disabled}> {esc(fld.label)}</label>')
    label = f'<label>{esc(fld.label)}</label>'
    if fld.kind == "choice":
        opts = "<option value=''>(default)</option>" + "".join(
            f'<option value="{esc(c)}"{" selected" if c == st["value"] else ""}>{esc(c)}</option>'
            for c in fld.choices)
        return f'{label}<select name="{name}" style="width:auto"{disabled}>{opts}</select>'
    if fld.kind == "json":
        hint = "stored — paste a new key to replace it" if st["is_set"] else "paste the JSON key"
        return (f'{label}<textarea name="{name}" rows=3 style="width:100%" '
                f'placeholder="{esc(hint)}"{disabled}></textarea>')
    if fld.secret:
        hint = (f"stored ({st['source']}) — leave empty to keep" if st["is_set"]
                else "paste to save")
        # "new-password" is the value browsers honour: "off" still lets them fill a saved
        # password here and the saved username into the text box above.
        return (f'{label}<input type=password name="{name}" autocomplete=new-password '
                f'data-lpignore=true data-1p-ignore placeholder="{esc(hint)}"{disabled}>')
    return (f'{label}<input name="{name}" value="{esc(st["value"])}" autocomplete=off '
            f'data-lpignore=true data-1p-ignore placeholder="{esc(fld.placeholder)}"{disabled}>')


def _section_form(section: settings.Section, rows: dict, user) -> str:
    if not section.fields:
        return ""
    disabled = "" if _is_admin(user) else " disabled"
    cells = []
    for fld in section.fields:
        st = settings.status(fld.name, rows)
        source = {"set here": "pill ok", "server environment": "pill",
                  "not set": "pill bad"}[st["source"]]
        clear = ""
        if st["source"] == "set here" and _is_admin(user):
            clear = (f' <button class="btn ghost" style="padding:0 6px;font-size:11px" '
                     f'name="__clear" value="{esc(fld.name)}">clear</button>')
        help_ = f'<div class=muted style="font-size:11px">{esc(fld.help)}</div>' if fld.help else ""
        cells.append(f'<div style="flex:1;min-width:230px;margin-bottom:8px">'
                     f'{_field_input(fld, st, disabled)}'
                     f'<div style="font-size:11px"><span class="{source}">{esc(st["source"])}'
                     f'</span> <code>{esc(fld.name)}</code>{clear}</div>{help_}</div>')
    button = ('<button>Save</button>' if _is_admin(user) else
              '<span class=muted>An administrator saves settings.</span>')
    return (f'<form method=post action="/admin/pipeline/settings/{esc(section.key)}">'
            f'<div class=row style="flex-wrap:wrap;gap:12px;align-items:flex-start">'
            f'{"".join(cells)}</div>{button}</form>')


def _steps_list(section: settings.Section) -> str:
    if not section.steps:
        return ""
    public = (os.environ.get("GROWTH_PUBLIC_URL") or "https://<your-domain>").rstrip("/")
    items = "".join(f"<li>{esc(step.replace('{public}', public))}</li>" for step in section.steps)
    return f'<details><summary class=muted>How to get these</summary><ol>{items}</ol></details>'


def _accounts(org_id: int, platform: str) -> list[dict]:
    return q("""SELECT id, external_id, display_name, connection_mode, status
                  FROM social_accounts WHERE org_id = %s AND platform = %s
              ORDER BY (connection_mode = 'oauth') DESC, updated_at DESC""", (org_id, platform))


def _platform_card(section: settings.Section, org_id: int, rows: dict, user) -> str:
    from .social import oauth
    key = section.provider
    ready = _readiness(key)
    manual = ready.mode == "manual" or key in autopilot.MANUAL_PLATFORMS
    dests = social.list_destinations(org_id, platform=key)
    accounts = _accounts(org_id, key)
    usable = [d for d in dests if d["status"] in social.PUBLISHABLE_STATUS]
    state = ("<span class=pill>manual posting</span>" if manual
             else _pill(ready.ok, "API ready", "not set up"))
    if ready.mode and not manual:
        # The live route (api, bot+webhook, ...) -- what the old social overview showed.
        state += f' <span class=pill>route: {esc(ready.mode)}</span>'

    # Closed by default: a page of sixteen open forms is unreadable. A "configure" link or a
    # save lands on #sec-<key>, and the page script opens that one section.
    open_attr = ""

    oauth_html = ""
    if section.oauth:
        ok, why = oauth.configured(section.oauth)
        connected = [a for a in accounts if a["connection_mode"] == "oauth"
                     and a["status"] == "connected"]
        who = ", ".join(esc(a["display_name"] or a["external_id"]) for a in connected)
        button = (f'<form method=post action="/admin/social/oauth/{esc(section.oauth)}/start" '
                  f'style="display:inline"><button {"" if ok and _is_admin(user) else "disabled"}>'
                  f'{"Reconnect" if connected else "Connect account"}</button></form>')
        oauth_html = (f'<div style="margin:8px 0"><b>Account:</b> '
                      f'{who or "<i>not connected</i>"} {button}'
                      + ("" if ok else f' <span class=muted>{esc(why)}</span>') + "</div>")

    dest_rows = "".join(
        f'<tr><td>{esc(d["destination_name"])}</td><td><code>{esc(d["external_destination_id"])}'
        f'</code></td><td><span class=pill>{esc(d["status"])}</span></td>'
        f'<td>{esc(social.destination_block(d, promotional=social.needs_promotional_clearance(key)) or "ready")}</td>'
        f'<td><form method=post action="/admin/social/destinations/{d["id"]}/verify" '
        f'style="display:inline"><button class="btn ghost">Verify</button></form></td></tr>'
        for d in dests)
    dest_table = (f'<table><tr><th>Destination</th><th>Id</th><th>Status</th><th>Gate</th><th></th>'
                  f'</tr>{dest_rows}</table>' if dests else
                  '<p class=muted>No destination yet.</p>')

    kind, mode = QUICK_DEFAULTS.get(key, ("channel", "api"))
    from .socialui import PLACE_HINT
    hint = PLACE_HINT.get(key, ("Identifier", ""))
    needs_oauth_first = bool(section.oauth) and not any(
        a["connection_mode"] == "oauth" for a in accounts)
    secret_label = {"discord": "Webhook URL", "youtube": "Refresh token (optional with Connect)",
                    }.get(key, "Per-destination secret (optional)")
    type_opts = "".join(f'<option{" selected" if t == kind else ""}>{t}</option>'
                        for t in ("channel", "group", "subreddit", "profile", "webhook", "thread"))
    quick = ""
    if _is_admin(user):
        quick = f"""<details{" open" if not dests else ""}><summary><b>Add a destination</b>
 — {esc(section.destination or "where to post")}</summary>
<form method=post action="/admin/pipeline/destinations/{esc(key)}" class=card>
{'<div class=warnbox>Connect the account above first; the destination uses its token.</div>' if needs_oauth_first and key != "reddit" else ""}
<div class=row style="flex-wrap:wrap;gap:10px;align-items:flex-end">
 <div style="flex:1;min-width:200px"><label>{esc(hint[0])}</label>
   <input name=external_destination_id required></div>
 <div style="flex:1;min-width:160px"><label>Display name</label>
   <input name=destination_name placeholder="Main"></div>
 <div><label>Type</label><select name=destination_type style="width:auto">{type_opts}</select></div>
 <div style="flex:1;min-width:200px"><label>{esc(secret_label)}</label>
   <input type=password name=secret autocomplete=off></div>
</div>
<div class=muted style="font-size:11px;margin:6px 0">{esc(hint[1])}</div>
<input type=hidden name=connection_mode value="{esc(mode)}">
<label class=chk><input type=checkbox name=confirm_posting value=1 checked> I confirm this
 account is allowed to post here (recorded with my name; managers and above)</label><br>
<button>Add, verify and enable</button></form></details>"""

    return f"""<details class=card id="sec-{esc(key)}"{open_attr} style="margin-bottom:10px">
<summary><b>{esc(section.title)}</b> {state}
 <span class=muted>{len(usable)} active destination(s)</span></summary>
<p class=muted>{esc(section.purpose)}</p>
{'' if ready.ok or not ready.detail else f'<div class=muted><b>Status:</b> {esc(ready.detail)}</div>'}
{_steps_list(section)}
{_section_form(section, rows, user)}
{oauth_html}
<h4 style="margin:10px 0 4px">Destinations</h4>{dest_table}
{quick}
</details>"""


def _engine_card(engine: dict) -> str:
    if engine["where"] == "none":
        status = ('<div class=warnbox><b>Video engine offline.</b> Videos and carousels are '
                  'rendered by the media worker (FFmpeg, voice, fonts). The web server '
                  'deliberately has no FFmpeg, so nothing renders until a worker is running. '
                  'Start it once on a machine with 2 vCPU / 4–8 GB RAM that can reach the '
                  'database:<pre>docker compose -f docker-compose.worker.yml up -d --build</pre>'
                  'It reports in here within a minute, picks up every key saved on this page, '
                  'and the web host hands rendering to it automatically.</div>')
    else:
        who = ", ".join(f"{esc(w['worker_id'])} (seen {int(w['age'])}s ago)"
                        for w in engine["workers"]) or "this host"
        status = f'<p>{_pill(engine["can_render"], "online", "cannot render")} on {who}</p>'
    caps = "".join(
        f"<tr><td>{esc(k)}</td><td>{_pill(bool(v[0]), 'ok', 'missing')}</td>"
        f"<td class=muted>{esc(str(v[1])[:220])}</td></tr>"
        for k, v in sorted((engine.get("caps") or {}).items()))
    table = f"<table>{caps}</table>" if caps else ""
    return (f'<div class=card id="video-engine"><h3 style="margin-top:0">Video engine</h3>'
            f'<p class=muted>Pipeline: research → script → compliance check → voice-over '
            f'(edge-tts, free) → scenes (motion graphics, product screens, Pixabay stock, self-hosted AI footage) → FFmpeg render (16:9 main, 9:16 '
            f'Short, thumbnail) → SEO → review.</p>{status}{table}</div>')


@router.get("/admin/pipeline/setup", response_class=HTMLResponse)
def pipeline_setup(user=Depends(require_viewer), msg: str = "", error: str = ""):
    org_id = require_org()
    settings.refresh()
    rows = settings.stored_rows()
    key_ok = crypto.available()
    foundation_note = (
        '<p>' + _pill(True, "encrypted key storage ready") + ' Every API key below is saved '
        'encrypted and applied to the app and the media worker within a minute — no redeploy.</p>'
        if key_ok else
        '<div class=warnbox><b>One server step is needed first.</b> API keys are stored '
        'encrypted, and the encryption key itself cannot live in the database it protects. '
        'Add <code>SOCIAL_SECRET_KEY</code> to the server environment once (generate it with '
        '<code>python -c "from cryptography.fernet import Fernet; '
        'print(Fernet.generate_key().decode())"</code>) and restart. Switches, ids and '
        'handles can already be saved here.</div>')
    def collapsible(sec, extra: str = "") -> str:
        named = [f for f in sec.fields if f.kind != "flag"] or list(sec.fields)
        done = sum(1 for f in named if settings.status(f.name, rows)["is_set"])
        pill = (_pill(True, "set") if named and done == len(named) else
                f'<span class=pill>{done} of {len(named)} set</span>' if done else
                '<span class=pill>not set</span>')
        return (f'<details class=card id="sec-{esc(sec.key)}" style="margin-bottom:10px">'
                f'<summary><b>{esc(sec.title)}</b> {pill}</summary>'
                f'<p class=muted>{esc(sec.purpose)}</p>{_steps_list(sec)}'
                f'{_section_form(sec, rows, user)}{extra}</details>')

    foundation = "".join(
        collapsible(s, _postiz_panel(user) if s.key == "postiz" else "")
        for s in settings.SECTIONS if s.group == "foundation")
    video = "".join(collapsible(s) for s in settings.SECTIONS if s.group == "video")
    platforms = "".join(_platform_card(s, org_id, rows, user)
                        for s in settings.SECTIONS if s.group == "platform")
    body = f"""{_flash(msg, error)}
<h2 id=foundation>Foundation</h2>{foundation_note}{foundation}
<h2>Video and audio</h2>{_engine_card(settings.video_engine())}{video}
<h2 id=platforms>Platforms</h2>
<p class=muted>For each platform: paste its keys and switch it on, connect the account, then add
the places to post (channels, communities, subreddits). "Add, verify and enable" checks the
credential with the platform and records your posting confirmation in one go.</p>
{platforms}
<script>
(function () {{
  function openTarget() {{
    var id = decodeURIComponent((location.hash || "").slice(1));
    var el = id && document.getElementById(id);
    if (el && el.tagName === "DETAILS") {{ el.open = true; el.scrollIntoView(); }}
  }}
  window.addEventListener("hashchange", openTarget);
  openTarget();
}})();
</script>"""
    return _page("Pipeline setup", "setup", body, user, org_id)


def _postiz_panel(user) -> str:
    """Connected Postiz channels, and the button that turns them into destinations."""
    from .social import postiz
    if not postiz.api_key():
        return ""
    channels = postiz.integrations()
    rows = "".join(
        f'<tr><td>{esc(str(c.get("name") or c.get("id")))}</td>'
        f'<td><code>{esc(str(c.get("identifier") or ""))}</code></td>'
        f'<td>{esc(postiz.PLATFORM_OF.get(str(c.get("identifier") or ""), "not used here"))}</td>'
        f'<td>{_pill(postiz._usable(c), "connected", "reconnect in Postiz")}</td></tr>'
        for c in channels)
    table = (f'<table><tr><th>Channel</th><th>Postiz type</th><th>Publishes as</th><th></th></tr>'
             f'{rows}</table>' if channels else
             f'<p class=muted>No channel found in Postiz yet. '
             f'{esc(postiz.last_error() or "Add your accounts there with Add channel.")}</p>')
    button = ('<form method=post action="/admin/pipeline/postiz/import" style="margin-top:8px">'
              '<button>Import channels from Postiz</button> <span class=muted>Each channel '
              'becomes a verified destination, ready for plans and the composer.</span></form>'
              if _is_admin(user) else "")
    return (f'<h4>Channels in Postiz</h4>{table}{button}'
            '<p><a class=btn href="/admin/postiz">Channels and communities →</a> '
            '<span class=muted>Pick the subreddits, Discord and Slack channels, groups and '
            'forums to post in.</span></p>')


@router.post("/admin/pipeline/postiz/import")
def pipeline_postiz_import(user=Depends(require_admin)):
    from .social import postiz
    org_id = require_org()
    if not postiz.enabled():
        return RedirectResponse("/admin/pipeline/setup?error=Save+a+Postiz+API+key+first."
                                "#sec-postiz", status_code=303)
    try:
        done = postiz.import_channels(org_id, user)
    except Exception as exc:  # noqa: BLE001 - shown to the operator
        return RedirectResponse(f"/admin/pipeline/setup?error={quote_plus(str(exc)[:300])}"
                                "#sec-postiz", status_code=303)
    social.register()
    audit("postiz_import", f"{len(done)} channel(s)", ", ".join(done)[:500])
    msg = (f"Imported {len(done)} channel(s) from Postiz: " + ", ".join(done)) if done else \
        "Postiz returned no channel this application can publish to."
    return RedirectResponse(f"/admin/pipeline/setup?msg={quote_plus(msg[:400])}#sec-postiz",
                            status_code=303)


@router.post("/admin/pipeline/settings/{section_key}")
async def pipeline_save_settings(section_key: str, request: Request,
                                 user=Depends(require_admin)):
    section = settings.SECTION_BY_KEY.get(section_key)
    if section is None:
        raise HTTPException(404, "No such settings section.")
    anchor = f"sec-{section.provider or section.key}"
    form = await request.form()
    names = {f.name for f in section.fields}
    target = str(form.get("__clear") or "")
    try:
        if target:
            if target not in names:
                raise settings.SettingError("That setting is not in this section.")
            settings.clear(target)
            audit("setting_cleared", target, section_key)
            message = f"{target} cleared; the server environment value (if any) applies again."
        else:
            changed = []
            for fld in section.fields:
                values = form.getlist(fld.name)
                if not values:
                    continue
                raw = values[-1] if fld.kind == "flag" else values[0]
                result = settings.save(fld.name, str(raw), user_id=user["id"])
                if result != "unchanged":
                    changed.append(fld.name)
            audit("settings_saved", section_key, ", ".join(changed))
            message = f"Saved {section.title}. Applied now; the worker picks it up within a minute."
    except settings.SettingError as exc:
        return RedirectResponse(f"/admin/pipeline/setup?error={esc(str(exc))}#{anchor}", 303)
    settings.refresh(force=True)
    return RedirectResponse(f"/admin/pipeline/setup?msg={esc(message)}#{anchor}", 303)


@router.post("/admin/pipeline/destinations/{platform}")
async def pipeline_quick_destination(platform: str, request: Request,
                                     user=Depends(require_admin)):
    """Account (reused or recorded) → destination → verify → posting confirmation, in one go."""
    org_id = require_org()
    back = f"/admin/pipeline/setup?{{}}#sec-{platform}"
    if platform not in QUICK_DEFAULTS:
        raise HTTPException(404, "Unknown platform.")
    form = await request.form()
    try:
        message = add_destination(
            org_id, user, platform,
            place=str(form.get("external_destination_id") or "").strip(),
            name=str(form.get("destination_name") or "").strip()[:200],
            kind=str(form.get("destination_type") or QUICK_DEFAULTS[platform][0]),
            mode=str(form.get("connection_mode") or QUICK_DEFAULTS[platform][1]),
            secret=str(form.get("secret") or "").strip() or None,
            confirm=bool(form.get("confirm_posting")), source="pipeline quick connect")
    except (crypto.CryptoUnavailable, ValueError) as exc:
        return RedirectResponse(back.format(f"error={esc(str(exc))}"), 303)
    return RedirectResponse(back.format(f"msg={esc(message)}"), 303)


def add_destination(org_id: int, user, platform: str, *, place: str, name: str = "",
                    kind: str = "", mode: str = "", secret: str | None = None,
                    confirm: bool = False, metadata: dict | None = None,
                    source: str = "pipeline") -> str:
    """Account (reused or recorded) → destination → verify → posting confirmation.

    Returns a one-line outcome. Raises ValueError / CryptoUnavailable when the destination
    cannot be created at all. Shared by the Setup form and the Communities importer.
    """
    kind = kind or QUICK_DEFAULTS.get(platform, ("channel", "api"))[0]
    mode = mode or QUICK_DEFAULTS.get(platform, ("channel", "api"))[1]
    accounts = _accounts(org_id, platform)
    account = next((a for a in accounts if a["status"] == "connected"), None)
    if account is None:
        account = one("""INSERT INTO social_accounts
                           (org_id, platform, external_id, display_name, status, connected_by,
                            connection_mode)
                         VALUES (%s,%s,'main',%s,'connected',%s,'api')
                         ON CONFLICT (org_id, platform, external_id) DO UPDATE
                           SET status = 'connected', updated_at = now()
                         RETURNING id""",
                      (org_id, platform, f"{_platform_label(platform)} account", user["id"]))
    dest = social.create_destination(
        org_id=org_id, account_id=account["id"], platform=platform,
        external_destination_id=place, destination_name=name or place,
        destination_type=kind, connection_mode=mode, secret=secret, created_by=user["id"],
        **({"metadata": metadata} if metadata else {}))
    audit("social_destination_created", f"destination #{dest['id']}",
          f"{platform} {place} ({source})")
    social.register()
    try:
        verdict = social.verify_destination(dest["id"], org_id)
        verdict_text = f"{verdict.status}: {verdict.detail}"
    except Exception as exc:  # noqa: BLE001 - the destination exists; report the verify problem
        verdict_text = f"verification could not run: {exc}"
    note = ""
    if confirm:
        if publishing.is_reviewer(user):
            social.confirm_posting(dest["id"], org_id, user, note=source)
            note = " Posting confirmed."
        else:
            note = " A manager still has to confirm posting is permitted."
    return "Destination added. Verify → " + verdict_text[:300] + "." + note



# =============================================================================== 2. create

#: The sources a brief can be built from, as offered on the Create page. 'manual' is a typed
#: topic; the rest name an existing internal origin. Crypto News is one source among several on
#: purpose -- Content Studio is not a news-only surface.
SOURCE_CHOICES = (("manual", "A topic I type"),
                  ("crypto_news", "A crypto news story"),
                  ("evergreen", "Evergreen explainer"),
                  ("product", "Product announcement"),
                  ("educational", "Educational topic"))

#: The brief, as rendered. (field, label, placeholder, rows); rows 0 means a single-line input.
BRIEF_INPUTS = (
    ("audience", "Audience", "e.g. Systematic crypto traders running their own backtests", 0),
    ("main_message", "Main message", "The one thing a reader should take away", 2),
    ("tone", "Tone", "e.g. Factual, attributed, no hype", 0),
    ("call_to_action", "Call to action", "e.g. Try a walk-forward test on your own strategy", 0),
    ("instructions", "Additional instructions", "Anything else the writer should know", 2),
)


def _source_panel(org_id: int, source_type: str, source_id: int) -> tuple[str, dict, str]:
    """Render the chosen source, and prefill the brief from it.

    The story is resolved from PostgreSQL against this organisation; the id in the query string
    only selects which row to *try*. A story belonging to another organisation reads exactly like
    one that does not exist, so the page cannot be used to probe for other tenants' ids.
    """
    from . import content_orchestrator as orch

    picker = "".join(
        f'<label class=chk><input type=radio name=source_pick value="{k}" '
        f'{"checked" if k == source_type else ""} onclick="this.form.source_type.value='
        f"'{k}'\"> {esc(label)}</label> " for k, label in SOURCE_CHOICES)
    chooser = f'<div class=muted style="font-size:12px;margin-bottom:8px">{picker}</div>'

    if source_type != "crypto_news" or not source_id:
        return chooser, {}, ""
    try:
        resolved = orch.resolve_source(org_id, "crypto_news", int(source_id))
    except orch.RunError as exc:
        return (chooser, {},
                f'<div class=badbox><b>{esc(str(exc))}</b> '
                f'<a href="/admin/crypto-news">Back to Crypto News</a></div>')
    except Exception:  # noqa: BLE001 - Crypto News being unavailable must not break this page
        log.exception("resolving crypto news story %s for the Create page failed", source_id)
        return (chooser, {},
                '<div class=badbox><b>That news story could not be loaded.</b> '
                'The Create page still works for a typed topic.</div>')

    ev = (resolved["sources"][0] or {}).get("evidence_snapshot", {}) if resolved["sources"] else {}
    assets = "".join(f'<span class=pill>{esc(a)}</span> ' for a in (ev.get("assets") or [])[:6])
    srcs = ev.get("sources") or []
    links = "".join(
        f'<li><a href="{esc(s.get("url") or "#")}" rel="noopener noreferrer" target=_blank>'
        f'{esc(s.get("publisher") or "source")}</a> '
        f'<span class=muted>{esc((s.get("published_at") or "")[:10])}</span></li>'
        for s in srcs[:6])
    from . import brand_promotion as bp

    # Stated, not hidden: for a news story the promotion is mandatory and cannot be switched off
    # here, so the page says so and shows exactly which brand, claim and destination will be used.
    promo = bp.promotion_for("text", "linkedin",
                             category=str(resolved.get("category") or ""),
                             event_type=str(resolved.get("event_type") or ""))
    mandatory = ""
    vbrief = bp.video_brief(category=str(resolved.get("category") or ""),
                            event_type=str(resolved.get("event_type") or ""))
    if bp.required_for("crypto_news", str(resolved.get("trend_label") or "")):
        mandatory = f"""<div class=flash style="margin:0 0 12px">
<b>Every news-generated asset automatically includes a {esc(bp.brand_name())} promotion after its
news-led content. Videos include a dedicated spoken and visual {esc(bp.brand_name())}
advertisement segment.</b>
<div class=muted style="font-size:12px;margin-top:4px">Order: news hook &rarr; news explanation
&rarr; transition &rarr; {esc(bp.brand_name())} advertisement &rarr; call to action. Advertised
capability: <b>{esc(vbrief.extras["ad_headline"])}</b> ({esc(vbrief.claim)}).</div>
<div class=muted style="font-size:12px;margin-top:4px">
Policy {esc(bp.POLICY_VERSION)} &middot; destination
<a href="{esc(bp.site_url())}" rel="noopener noreferrer" target=_blank>{esc(bp.site_label())}</a>
&middot; every output is checked for its mention, product context, call to action and link before
it reaches Review. The editorial angle and brief below are yours to change; the promotion is not
optional for news.</div>
<div class=muted style="font-size:12px;margin-top:6px"><i>{esc(promo.text)}</i></div></div>"""

    card = mandatory + f"""<div class=card style="background:var(--chip);margin:0 0 12px">
<div style="margin-bottom:4px"><span class=pill>{esc(ev.get('category') or 'news')}</span>
<span class=pill>{esc(ev.get('verification_status') or 'unverified')}</span>{assets}</div>
<div style="font-weight:650"><a href="/admin/crypto-news/stories/{int(source_id)}">
{esc(ev.get('headline') or '')}</a></div>
<div class=muted style="font-size:13px;margin-top:4px">{esc((ev.get('summary') or '')[:300])}</div>
<div class=muted style="font-size:12px;margin-top:6px">
Trend {float(ev.get('trend_score') or 0):.0f} &middot;
Relevance {float(ev.get('relevance_score') or 0):.0f} &middot;
{len(srcs)} reporting source(s)</div>
<ul class=muted style="font-size:12px;margin:6px 0 0">{links}</ul>
<div class=muted style="font-size:12px;margin-top:6px">The evidence above is snapshotted with
the run. Editing the brief below does not change it.</div></div>"""
    return chooser + card, resolved.get("brief") or {}, ""


def _brief_fields(defaults: dict, angles: str) -> str:
    """The editable editorial brief. Prefilled from the source, edited freely."""
    rows = []
    for key, label, placeholder, lines in BRIEF_INPUTS:
        value = esc(str(defaults.get(key) or ""))
        if lines:
            rows.append(f'<div style="margin-top:10px"><label>{esc(label)}</label>'
                        f'<textarea name={key} rows={lines} '
                        f'placeholder="{esc(placeholder)}">{value}</textarea></div>')
        else:
            rows.append(f'<div style="margin-top:10px"><label>{esc(label)}</label>'
                        f'<input name={key} value="{value}" '
                        f'placeholder="{esc(placeholder)}"></div>')
    return (f'<label>Topic <span class=muted>(optional: leave empty and Grok picks one from '
            f"VyomQuant's features and content pillars)</span></label>"
            f'<textarea name=topic rows=2 placeholder="e.g. Why most crypto backtests lie: '
            f'overfitting in one example">{esc(str(defaults.get("topic") or ""))}</textarea>'
            f'<div style="margin-top:10px;max-width:260px"><label>Angle</label>'
            f'<select name=angle>{angles}</select></div>'
            + "".join(rows))


def _also_formats(fmt: str) -> str:
    """Extra formats to produce from the same brief, in the same run."""
    others = [(k, label) for k, label, _ in FORMATS if k != fmt] + (
        [] if fmt == "article" else [("article", "Article draft")])
    if not others:
        return ""
    boxes = "".join(f'<label class=chk><input type=checkbox name=also_formats value="{k}"> '
                    f'{esc(label)}</label> ' for k, label in others)
    return ('<div style="margin-top:12px"><label>Also make, from the same brief</label>'
            '<div class=muted style="font-size:12px">One production run, one brief, several '
            'outputs. Each is tracked and retried on its own.</div>'
            f'{boxes}</div>')


@router.get("/admin/pipeline/create", response_class=HTMLResponse)
def pipeline_create(user=Depends(require_viewer), msg: str = "", error: str = "",
                    fmt: str = "text", source_type: str = "manual", source_id: int = 0):
    org_id = require_org()
    fmt = fmt if fmt in autopilot.FORMAT_KIND else "text"
    source_html, brief_defaults, source_error = _source_panel(org_id, source_type, source_id)
    engine = settings.video_engine()
    dests = [d for d in social.list_destinations(org_id)
             if d["status"] in social.PUBLISHABLE_STATUS and d["connection_mode"] != "manual"]

    icons = {"text": "M4 6h16M4 11h16M4 16h10", "carousel": "M3 6h12v12H3zM17 8h2v8h-2zM21 9v6",
             "video": "M3 6h13v12H3zM16 10l5-3v10l-5-3z"}
    minutes = {"text": "about 1 minute", "carousel": "about 2 minutes",
               "video": "script in 1 min, video 5-15 min"}
    # Switching between Text, Carousel and Video keeps the chosen story: before this the cards
    # linked to `?fmt=` alone, so a news story silently became a plain topic run.
    keep = (f"&amp;source_type={quote_plus(source_type)}&amp;source_id={int(source_id)}"
            if source_type != "manual" and source_id else "")
    tabs = "<div class=fmts>" + "".join(
        f'<a class="fmt {"on" if k == fmt else ""}" href="/admin/pipeline/create?fmt={k}{keep}">'
        f'<svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" '
        f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{icons[k]}"/></svg><b>{esc(label)}</b><span>{esc(minutes[k])}</span></a>'
        for k, label, _ in FORMATS) + "</div>"
    describe = next(d for k, _, d in FORMATS if k == fmt)
    boxes = []
    for d in dests:
        ok, why = autopilot.accepts(d["platform"], fmt)
        label = f'{esc(_platform_label(d["platform"]))} · {esc(d["destination_name"])}'
        if ok:
            boxes.append(f'<label class=chk><input type=checkbox name=destination_ids '
                         f'value="{d["id"]}" checked> {label}</label><br>')
        else:
            boxes.append(f'<label class="chk muted"><input type=checkbox disabled> {label} '
                         f'<span style="font-size:11px">({esc(why)})</span></label><br>')
    dest_html = "".join(boxes) or ('<div class=muted>No platform is connected yet. '
                                   '<a href="/admin/pipeline/setup#platforms">Connect one</a> to '
                                   'post automatically.</div>')
    copy_html = ""
    if fmt in manualpost.FORMAT_PLATFORMS:
        extra = manualpost.unconnected(org_id, fmt)
        if extra:
            what = "slides and caption" if fmt == "carousel" else "the video and its caption"
            copy_html = (
                '<div style="margin-top:10px"><label>Also make it for platforms not connected '
                f'yet</label><div class=muted style="font-size:12px">The same {what}, with a '
                'caption written for each platform, goes to Review; once approved it waits in '
                '<a href="/admin/social/manual-queue">Manual posting</a> with the files to '
                'download and post by hand.</div>'
                + "".join(f'<label class=chk><input type=checkbox name=hand_platforms '
                          f'value="{k}" checked> {esc(manualpost.label(k))}</label> '
                          for k in extra)
                + (f'<div class=muted style="font-size:12px">Not offered: '
                   f'{esc(", ".join(manualpost.label(p) for p in manualpost.not_offered(fmt)))}'
                   f' (their posting API takes no {"images" if fmt == "carousel" else "video"}'
                   f'). Their caption comes from Text posts; the files are in the '
                   f'<a href="/admin/media">media library</a>.</div>'
                   if manualpost.not_offered(fmt) else "") + '</div>')
    elif fmt == "text":
        connected = {d["platform"] for d in dests}
        extra = [k for k in DRAFT_ONLY_CHANNELS if k not in connected]
        if extra:
            copy_html = (
                '<div style="margin-top:10px"><label>Also write drafts for platforms not '
                'connected yet</label><div class=muted style="font-size:12px">Each gets copy '
                'written for its own style and rules, checked for compliance, and waits in Review '
                'for you to copy and post by hand. Connecting a platform moves it to the list '
                'above, where it posts automatically.</div>'
                + "".join(f'<label class=chk><input type=checkbox name=draft_platforms '
                          f'value="{k}" checked> {esc(_draft_label(k))}</label> ' for k in extra)
                + '<div class=muted style="font-size:12px"><a href="#" onclick="document.'
                  'querySelectorAll(\'[name=draft_platforms]\').forEach(c=>c.checked=true);'
                  'return false">all</a> · <a href="#" onclick="document.querySelectorAll('
                  '\'[name=draft_platforms]\').forEach(c=>c.checked=false);return false">none'
                  '</a></div></div>')
    warn = ""
    if fmt in ("video", "carousel") and not engine["can_render"]:
        warn = ('<div class=warnbox><b>The video engine is offline</b>, so this will queue and '
                'wait. <a href="/admin/pipeline/setup#video-engine">Start the media worker</a>.'
                '</div>')
    angles = "".join(f'<option value="{a}">{a.replace("_", " ")}</option>' for a in llm.ANGLES)
    owner_box = ('<label class=chk><input type=checkbox name=auto_approve value=1> Approve and '
                 'schedule automatically (owner; compliance gate and destination rules still '
                 'apply)</label>' if user["role"] == "owner" else "")
    from . import looks
    look_box = ""
    if fmt in ("carousel", "video"):
        look_box = (f'<div class=step><div class=sn>2</div><div class=sb><label>Look</label>'
                    f'{looks.theme_picker("look", looks.DEFAULT_THEME)}')
        if fmt == "video":
            look_box += (f'<div class=two2><div><label>Narrator</label><select name=voice>'
                         f'{looks.voice_options()}</select></div><div><label>Length</label>'
                         f'<select name=length>{VIDEO_LENGTH_OPTIONS}</select></div></div>'
                         f'<div style="margin-top:10px"><label>AI footage style</label>'
                         f'<select name=ai_style>{looks.ai_style_options()}</select>'
                         f'<span class=muted style="font-size:13px"> Used for the self-hosted '
                         f'GPU shots; Auto picks the style that suits the topic.</span></div>'
                         f'<label class=chk style="margin-top:10px"><input type=checkbox '
                         f'name=approve_script value=1 checked> Show me the script and scenes '
                         f'first; nothing is voiced or rendered until I press Make the video'
                         f'</label>')
        look_box += '</div></div>'
    can = _is_admin(user)
    # Everything after the source: the brief, then the look, then where it goes. Numbered from 2
    # because the source is step 1 whether it is a story or a typed topic.
    brief_box = _brief_fields(brief_defaults, angles)
    also_box = _also_formats(fmt)
    # Step 1 is the source and its brief, step 2 the look (video and carousel only), and the
    # last step is where it goes -- the same numbering the page had, with the topic box grown
    # into a brief.
    where_n = "3" if look_box else "2"
    form = f"""<form method=post action="/admin/pipeline/create/run" class="card makeform">
<input type=hidden name=format value="{fmt}">
<input type=hidden name=source_type value="{esc(source_type)}">
<input type=hidden name=source_id value="{int(source_id)}">
<p class=muted style="margin-top:0">{esc(describe)}</p>{warn}{source_error}
<div class=step><div class=sn>1</div><div class=sb><label>Source and brief</label>
{source_html}{brief_box}</div></div>
{look_box}
<div class=step><div class=sn>{where_n}</div><div class=sb><label>Where it goes</label>
<div>{dest_html}</div>{copy_html}{also_box}<div style="margin-top:8px">{owner_box}</div></div></div>
<div class=gobar><button class=big {"" if can else "disabled"}>Generate content</button>
<span class=muted>{"Everything goes to Review first: nothing is posted until you approve it." if can else "An administrator starts generation."}</span></div>
</form>"""

    runs = q("""SELECT r.*, p.name AS plan_name, v.stage AS v_stage, v.status AS v_status
                  FROM autopilot_runs r JOIN autopilot_plans p ON p.id = r.plan_id
                  LEFT JOIN video_projects v ON v.id = r.video_project_id
                 WHERE r.org_id = %s ORDER BY r.created_at DESC LIMIT 15""", (org_id,))
    from . import reviewui
    run_media = reviewui.media_for_items(
        [i for r in runs for i in (r["item_id"], r.get("short_item_id")) if i])
    projects = {p["id"]: p for p in q(
        "SELECT * FROM video_projects WHERE id = ANY(%s)",
        ([r["video_project_id"] for r in runs if r.get("video_project_id")],))}

    def status_cell(r: dict) -> str:
        project = projects.get(r.get("video_project_id"))
        if project is None:
            return f"<span class=pill>{esc(r['status'])}</span>"
        j = reviewui.journey(project)
        return f"<span class=pill>{j['label']}</span> {j['action']}"

    def review_link(r: dict) -> str:
        item = r["item_id"] or r.get("short_item_id")
        return f"<a href='/admin/review/{item}'>review →</a>" if item else ""

    run_rows = "".join(
        f"<tr><td>{r['created_at']:%m-%d %H:%M}</td><td>{esc(r['plan_name'][:40])}</td>"
        f"<td>{status_cell(r)}"
        + f"</td><td>{esc((r['topic'] or '')[:70])}"
        + "".join(f"<div style='margin-top:4px'>{reviewui.thumbs_html(run_media.get(i), i, 40)}"
                  f"</div>" for i in (r["item_id"], r.get("short_item_id"))
                  if i and run_media.get(i))
        + f"</td><td class=muted>{esc((r['detail'] or '')[:140])}</td><td>"
        + review_link(r) + "</td></tr>" for r in runs)
    batches = q("""SELECT b.id, b.topic, b.created_at, count(d.id) AS n,
                          string_agg(DISTINCT d.channel, ', ') AS channels
                     FROM content_batches b LEFT JOIN drafts d ON d.batch_id = b.id
                    WHERE b.created_at > now() - interval '14 days'
                 GROUP BY b.id ORDER BY b.created_at DESC LIMIT 8""")
    batch_rows = "".join(
        f"<tr><td>{b['created_at']:%m-%d %H:%M}</td><td>{esc((b['topic'] or '')[:70])}</td>"
        f"<td>{b['n']} draft(s)</td><td class=muted>{esc((b['channels'] or 'still writing…')[:140])}</td>"
        f"<td><a href='/admin/pipeline/review#batch-{b['id']}'>review →</a></td></tr>"
        for b in batches)
    runs_html = _production_runs(org_id, user)
    batch_html = (f"""<h2>Copy drafts for unconnected platforms</h2>
<p class=muted>Written for you to copy and post by hand. They are listed first on Review,
grouped under their request.</p>
<table><tr><th>When</th><th>Topic</th><th>Drafts</th><th>Platforms</th><th></th></tr>
{batch_rows}</table>""" if batch_rows else "")
    css = """<style>
.fmts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:4px 0 14px}
.fmt{display:flex;flex-direction:column;gap:4px;padding:16px 18px;border:1.5px solid var(--line);
 border-radius:14px;background:var(--panel);color:var(--text)}
.fmt svg{color:var(--accent);margin-bottom:4px}.fmt span{font-size:13px;color:var(--muted)}
.fmt:hover{border-color:var(--accent);text-decoration:none}
.fmt.on{border-color:var(--accent);box-shadow:var(--ring);background:color-mix(in srgb,var(--accent) 6%,var(--panel))}
.makeform .step{display:flex;gap:14px;padding:14px 0;border-top:1px solid var(--line)}
.makeform .step:first-of-type{border-top:0}
.sn{flex:none;width:28px;height:28px;border-radius:50%;background:var(--accent);color:#fff;
 display:flex;align-items:center;justify-content:center;font-weight:700;font-size:14px}
.sb{flex:1;min-width:0}.sb>label{display:block;font-weight:650;color:var(--text);font-size:14px;margin-bottom:6px}
.two2{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}
.gobar{display:flex;gap:14px;align-items:center;padding-top:14px;border-top:1px solid var(--line)}
@media(max-width:700px){.fmts{grid-template-columns:1fr}.two2{grid-template-columns:1fr}}
</style>"""
    body = f"""{css}{_flash(msg, error)}
<h2 style="margin-top:0">What do you want to make?</h2>
{tabs}
{form}
<p class=muted>To generate on a cadence instead (e.g. 3 posts a week, a video every Friday), use
the <a href="/admin/autopilot">Schedules</a> tab. Scheduled firing is
{_pill(autopilot.enabled(), 'on', 'off')} (<a href="/admin/pipeline/setup#sec-autopilot">switch</a>).</p>
{runs_html}
<h2>In progress and recent</h2>
<table><tr><th>When</th><th>Request</th><th>Status</th><th>Topic</th><th>Detail</th><th></th></tr>
{run_rows or "<tr><td colspan=6 class=muted>Nothing generated yet.</td></tr>"}</table>
{batch_html}"""
    return _page("Create content", "create", body, user, org_id)


#: How each output state reads, and which pill tone it takes. Keyed by
#: `content_run_outputs.status`.
OUTPUT_STATE = {
    "pending": ("Pending", ""),
    "generating": ("Generating…", "warn"),
    "generated": ("Generated", "ok"),
    "compliance_blocked": ("Compliance blocked", "bad"),
    "brand_blocked": ("Brand validation blocked", "bad"),
    "needs_review": ("Needs review", "warn"),
    "approved": ("Approved", "ok"),
    "rejected": ("Rejected", ""),
    "published": ("Published", "ok"),
    "failed": ("Failed", "bad"),
    "cancelled": ("Cancelled", ""),
}


def _brand_cell(output: dict) -> str:
    """The brand-promotion verdict for one output, with the CTA it used."""
    if not output.get("brand_required"):
        return '<span class=muted style="font-size:12px">not required</span>'
    check = output.get("brand_check") or {}
    if not check:
        return '<span class="pill warn">brand pending</span>'
    if check.get("ok"):
        cta = esc(str(output.get("brand_cta_url") or ""))
        return (f'<span class="pill ok">brand ok</span> '
                f'<span class=muted style="font-size:11px">{esc(str(output.get("brand_cta_key") or ""))}'
                f' &rarr; {cta}</span>')
    missing = "; ".join(str(m) for m in (check.get("missing") or []))[:140]
    waived = (f' <span class=muted style="font-size:11px">waived: '
              f'{esc(str(output.get("brand_override_reason") or "")[:60])}</span>'
              if output.get("brand_override_by") else "")
    return f'<span class="pill bad">brand missing</span> <span class=muted style="font-size:11px">{esc(missing)}</span>{waived}'


def _output_link(output: dict) -> str:
    """Where to go to act on this output, by the table its artefact landed in."""
    kind, asset_id = output.get("generated_asset_type"), output.get("generated_asset_id")
    if not asset_id:
        return ""
    if kind == "video_project":
        return f'<a href="/admin/video/{asset_id}">video project &rarr;</a>'
    if kind == "content_item":
        return f'<a href="/admin/review/{asset_id}">review &rarr;</a>'
    if kind == "draft":
        return f'<a href="/admin/pipeline/review#draft-{asset_id}">draft &rarr;</a>'
    if kind == "autopilot_plan":
        return '<span class=muted>starting…</span>'
    if kind == "carousel":
        slides = (output.get("asset_manifest") or {}).get("slides") or []
        thumbs = "".join(
            f'<a href="/admin/media/{int(sl["asset_id"])}/download" target=_blank '
            f'title="slide {int(sl["position"])}: {esc(str(sl.get("role") or sl.get("kind") or ""))}'
            f'{"" if (sl.get("verification") or {}).get("ok") else " (image check failed)"}">'
            f'<img src="/admin/media/{int(sl["asset_id"])}/download" alt="slide '
            f'{int(sl["position"])}" style="width:54px;height:68px;object-fit:cover;'
            f'border-radius:4px;margin:2px;border:2px solid '
            f'{"transparent" if (sl.get("verification") or {}).get("ok") else "#e5484d"}"></a>'
            for sl in slides)
        return f'<div>{thumbs}</div><span class=muted style="font-size:11px">' \
               f'{len(slides)} slides &middot; click a slide to download</span>'
    return ""


def _production_runs(org_id: int, user) -> str:
    """The production dashboard: one block per run, one row per output.

    Deliberately reads the output rows rather than assuming a queued job succeeded. An output is
    only 'generated' once its artefact exists, which `content_orchestrator.sweep` establishes by
    reading the artefact's own table.
    """
    from . import content_orchestrator as orch

    runs = orch.recent_runs(org_id, limit=8)
    if not runs:
        return ""
    can = _is_admin(user)
    blocks = []
    for run in runs:
        detail = orch.run_detail(int(run["id"]), org_id)
        if detail is None:
            continue
        rows = []
        for o in detail["outputs"]:
            label, tone = OUTPUT_STATE.get(o["status"], (o["status"], ""))
            what = o["format"] + (f" · {o['channel']}" if o["channel"] else "")
            retry = ""
            if can and o["status"] in ("failed", "compliance_blocked", "brand_blocked"):
                retry = (f'<form method=post style="display:inline" '
                         f'action="/admin/pipeline/output/{o["id"]}/retry">'
                         f'<button class="btn ghost" style="padding:2px 8px;font-size:12px">'
                         f'retry</button></form>')
            if can and o["status"] == "needs_review" and o.get("generated_asset_type") == "carousel":
                retry += "".join(
                    f'<form method=post style="display:inline" '
                    f'action="/admin/pipeline/output/{o["id"]}/review">'
                    f'<input type=hidden name=decision value="{d}">'
                    f'<button class="btn {"" if d == "approve" else "ghost"}" '
                    f'style="padding:2px 8px;font-size:12px">{d}</button></form> '
                    for d in ("approve", "reject"))
            rows.append(
                f'<tr><td>{esc(what)}</td>'
                f'<td><span class="pill {tone}">{esc(label)}</span></td>'
                f'<td>{_brand_cell(o)}</td>'
                f'<td class=muted>{esc(str(o.get("error_message") or "")[:160])}</td>'
                f'<td>{_output_link(o)} {retry}</td></tr>')
        done, bad = int(run["completed_outputs"] or 0), int(run["failed_outputs"] or 0)
        total = int(run["requested_outputs"] or 0)
        src = (f' · from <a href="/admin/crypto-news/stories/{int(run["source_id"])}">'
               f'{esc(str(run["source_title"] or "a news story")[:70])}</a>'
               if run["source_type"] == "crypto_news" and run["source_id"] else "")
        blocks.append(f"""<div class=card style="margin:10px 0">
<div class=row style="justify-content:space-between;align-items:baseline;gap:10px">
<div><b>Run #{int(run['id'])}</b> <span class=muted>{esc((run['topic'] or '(topic chosen by the model)')[:80])}</span>{src}</div>
<div><span class="pill {'ok' if run['status'] == 'completed' else ('bad' if run['status'] == 'failed' else 'warn')}">{esc(str(run['status']))}</span>
<span class=muted style="font-size:12px">{done} of {total} done{f', {bad} failed' if bad else ''}</span></div></div>
<table style="margin-top:8px"><tr><th>Output</th><th>State</th><th>Brand promotion</th><th>Detail</th><th></th></tr>
{"".join(rows)}</table></div>""")
    return ("<h2 id=runs>Production runs</h2><p class=muted>One brief, every output it asked for. A "
            "failure on one output keeps the others and can be retried on its own.</p>"
            + "".join(blocks))


@router.post("/admin/pipeline/output/{output_id}/retry")
def pipeline_retry_output(output_id: int, user=Depends(require_admin)):
    """Re-queue one failed output. Refuses anything that already produced an artefact."""
    from . import content_orchestrator as orch

    org_id = require_org()
    try:
        orch.retry_output(output_id, org_id, user)
    except orch.RunError as exc:
        return RedirectResponse(f"/admin/pipeline/create?error={quote_plus(str(exc))}", 303)
    return RedirectResponse(
        f"/admin/pipeline/create?msg={quote_plus(f'Output #{output_id} is being made again.')}",
        303)


@router.post("/admin/pipeline/output/{output_id}/review")
async def pipeline_review_output(output_id: int, request: Request, user=Depends(require_admin)):
    """Approve or reject an output that has no destination to file it to (a carousel made for
    manual download). Approval never publishes anything."""
    from . import content_orchestrator as orch

    org_id = require_org()
    form = await request.form()
    try:
        status = orch.review_output(output_id, org_id, user, str(form.get("decision") or ""))
    except orch.RunError as exc:
        return RedirectResponse(f"/admin/pipeline/create?error={quote_plus(str(exc))}", 303)
    return RedirectResponse(
        f"/admin/pipeline/create?msg={quote_plus(f'Output #{output_id} is {status}.')}", 303)


@router.post("/admin/pipeline/create/run")
async def pipeline_create_run(request: Request, user=Depends(require_admin)):
    org_id = require_org()
    form = await request.form()
    fmt = str(form.get("format") or "text")
    ids = [int(v) for v in form.getlist("destination_ids") if str(v).isdigit()]
    drafts_for = [k for k in dict.fromkeys(form.getlist("draft_platforms"))
                  if k in DRAFT_ONLY_CHANNELS] if fmt == "text" else []
    topic = str(form.get("topic") or "")
    angle = str(form.get("angle") or "educational")
    angle = angle if angle in llm.ANGLES else "educational"
    batch_note = ""
    if fmt in manualpost.FORMAT_PLATFORMS:
        hand = [str(v) for v in form.getlist("hand_platforms")]
        ids += [i for i in manualpost.destinations_for(org_id, hand, fmt, user) if i not in ids]
    source_type = str(form.get("source_type") or "manual")
    source_id_raw = int(form.get("source_id") or 0) or None
    back = (f"&source_type={quote_plus(source_type)}&source_id={int(source_id_raw)}"
            if source_type != "manual" and source_id_raw else "")
    channels: list[str] = []
    if drafts_for and source_type == "crypto_news":
        # A news story's drafts for unconnected platforms are outputs of the run, so they get
        # the story's evidence, the creative brief and the verified promotion. The legacy copy
        # batch below has none of those.
        channels, drafts_for = [c for c in drafts_for if c in llm.PLATFORM_SPECS], []
    if drafts_for:
        batch_id = start_copy_drafts(topic, angle, drafts_for)
        batch_note = (f" Drafts for {len(drafts_for)} unconnected platform(s) are being written: "
                      f"/admin/studio/{batch_id}")
        if not ids:
            return RedirectResponse(f"/admin/studio/{batch_id}", 303)
    # One production run for everything this brief asked for. The run reaches exactly the
    # generators this handler used to call directly -- `autopilot.run_once` for a format bound to
    # a destination, `video.create_project` for a video with none -- and starts them in this
    # request, because both only persist a row and queue the real work. What it adds is a shared
    # identity: each output has its own state, its own job and its own retry.
    from . import content_orchestrator as orch

    also = [k for k in form.getlist("also_formats") if k in orch.FORMATS]
    brief = {k: str(form.get(k) or "") for k, _, _, _ in BRIEF_INPUTS}
    source_type = source_type if source_type in orch.SOURCE_TYPES else "manual"
    source_id = source_id_raw
    try:
        detail = orch.create_content_run(
            org_id=org_id, user=user,
            source_type=source_type, source_id=source_id,
            topic=topic, angle=angle,
            formats=[fmt, *also],
            destination_ids=ids,
            channels=channels,
            brief=brief,
            auto_approve=bool(form.get("auto_approve")),
            video_settings={"pillar": "educational",
                            "approve_script": bool(form.get("approve_script")),
                            "length": str(form.get("length") or ""),
                            "theme": str(form.get("look") or ""),
                            "voice": str(form.get("voice") or ""),
                            "ai_style": str(form.get("ai_style") or "")},
        )
    except (orch.RunError, ValueError) as exc:
        return RedirectResponse(f"/admin/pipeline/create?fmt={esc(fmt)}{back}&error={esc(str(exc))}",
                                303)
    failed = [o for o in detail["outputs"] if o["status"] == "failed"]
    if failed and len(failed) == len(detail["outputs"]):
        reason = str(failed[0].get("error_message") or "Nothing could be started.")
        return RedirectResponse(f"/admin/pipeline/create?fmt={esc(fmt)}{back}&error={esc(reason)}", 303)
    batch_note += f" Run #{detail['run']['id']}."
    where = {"text": "The drafts reach Review in about a minute.",
             "carousel": "Slides render on the worker, then reach Review.",
             "video": ("The script is being written (about a minute). Open the video link "
                       "below to approve it; the video is then made straight away."
                       if form.get("approve_script") else
                       "The video pipeline has started; progress shows below. The long cut and "
                       "the Short reach Review when rendering finishes.")}[fmt]
    return RedirectResponse(
        f"/admin/pipeline/create?fmt={esc(fmt)}{back}&msg={esc('Started. ' + where + batch_note)}", 303)


#: Length choices for a narrated video (video.LENGTHS).
VIDEO_LENGTH_OPTIONS = (
    '<option value="">From the topic, else long (9-11 min)</option>'
    '<option value="short">Short: under a minute (Short/Reel)</option>'
    '<option value="standard">Standard: 3-5 minutes</option>'
    '<option value="long">Long: 9-11 minutes</option>')


#: Channels the model can write for (llm.PLATFORM_SPECS) that are offered as copy-and-post
#: drafts when no destination for them is connected. Long-form article channels stay on the
#: Long-form tab, which is where an article is edited.
DRAFT_ONLY_CHANNELS = ("x", "linkedin", "instagram", "facebook", "threads", "tiktok",
                       "pinterest", "reddit", "telegram", "discord", "whatsapp", "bluesky",
                       "mastodon", "quora", "tradingview")

#: Draft channels whose text is a video script or outline. They are not offered as text drafts
#: (a script on its own is not something to post); a pending one on Review can be turned into a
#: video project, whose script is approved on the video page before the video is made.
VIDEO_SCRIPT_CHANNELS = ("youtube", "youtube_short", "reels")


def _draft_label(key: str) -> str:
    from . import studio
    return studio.LABEL.get(key) or {"tiktok": "TikTok", "pinterest": "Pinterest",
                                     "bluesky": "Bluesky", "mastodon": "Mastodon"}.get(
        key, _platform_label(key))


def start_copy_drafts(topic: str, angle: str, channels: list[str]) -> int:
    """Write one draft per channel in the background and return the batch id at once.

    Drafts land in Review (the `drafts` table, the same path as the Long-form tab) after the
    compliance check; nothing is posted. A failure on one channel costs that channel only."""
    from concurrent.futures import ThreadPoolExecutor

    from . import studio
    from .common import save_draft

    topic = (topic or "").strip()[:500]
    batch = one("INSERT INTO content_batches (topic, angle) VALUES (%s,%s) RETURNING id",
                (topic or "(the model is choosing a topic)", angle))

    def work():
        nonlocal topic
        try:
            if not topic:
                topic = autopilot.pick_topic({"id": 0, "topics": []}, 0)
                q("UPDATE content_batches SET topic = %s WHERE id = %s", (topic, batch["id"]))
            with ThreadPoolExecutor(max_workers=min(6, len(channels))) as pool:
                results = list(pool.map(lambda ch: studio._generate_one(topic, angle, ch),
                                        channels))
            for ch, d, err in results:
                if err or not d or not d.get("body"):
                    log.warning("copy draft for %s failed: %s", ch, err)
                    continue
                row = save_draft("content", ch, d.get("title"), d["body"])
                q("UPDATE drafts SET batch_id = %s WHERE id = %s", (batch["id"], row["id"]))
        except Exception:  # noqa: BLE001 - a background thread has nowhere to raise to
            log.exception("copy drafts for batch %s failed", batch["id"])

    _in_background(work, f"copy-drafts-{batch['id']}")
    return batch["id"]


def _in_background(fn, name: str) -> None:
    import threading
    threading.Thread(target=fn, name=name, daemon=True).start()


# =============================================================================== post preview

@router.get("/admin/pipeline/item/{item_id}")
def pipeline_item_preview(item_id: int, user=Depends(require_viewer)):
    """Kept for old links: the post's media and review now live on one page."""
    return RedirectResponse(f"/admin/review/{item_id}", status_code=303)


# =============================================================================== 3. review

@router.get("/admin/pipeline/review", response_class=HTMLResponse)
def pipeline_review(user=Depends(require_viewer)):
    """The one Review inbox. Two kinds of work used to wait in two queues on two pages --
    social posts on Publishing approvals, email/outreach/long-form drafts on Approvals. Both are
    listed here; a social post opens its per-platform review, a draft is decided in place."""
    org_id = require_org()
    items = q(f"""SELECT i.id, i.title, i.status, i.created_at, i.asset_id, i.video_project_id,
                         array_agg(DISTINCT t.platform) AS platforms,
                         count(t.id) AS targets,
                         count(*) FILTER (WHERE t.status = 'processing') AS preparing,
                         count(*) FILTER (WHERE t.status = 'conversion_failed') AS conv_failed
                    FROM social_content_items i
                    JOIN social_platform_targets t ON t.item_id = i.id
                   WHERE i.org_id = %s
                     AND t.status IN {PENDING_TARGET + ("processing", "conversion_failed")!r}
                GROUP BY i.id ORDER BY i.created_at DESC LIMIT 60""", (org_id,))
    from . import reviewui
    pics = reviewui.media_for_items([i["id"] for i in items])
    def qcard(i: dict) -> str:
        entry = pics.get(i["id"])
        media_html = (f"<div class=media>{reviewui.thumbs_html(entry, i['id'], 72)}</div>"
                      if entry else "<div class='media none'>text post</div>")
        chips = "".join(f"<span class=pill>{esc(_short(_platform_label(p)))}</span>"
                        for p in (i["platforms"] or []))
        state = ""
        if i["preparing"]:
            state += (" <span class='pill warn' title='The worker is making each platform&#39;s "
                      "size of the images or video; approval opens when it finishes'>"
                      "preparing media</span>")
        if i["conv_failed"]:
            state += " <span class='pill bad'>media conversion failed</span>"
        return (f"<div class=qcard>{media_html}"
                f"<a class=t href='/admin/review/{i['id']}'>"
                f"{esc((i['title'] or '(untitled)')[:90])}</a>"
                f"<div class=meta><span>{esc(reviewui.kind_label(entry))}</span>·"
                f"<span>{_when(i['created_at'])}</span>{state}</div>"
                f"<div class=meta>{chips}</div>"
                f"<div class=act><a class=btn href='/admin/review/{i['id']}'>Review →</a>"
                f"<span class=muted style='font-size:13px'>{i['targets']} platform "
                f"version{'s' if i['targets'] != 1 else ''}</span></div></div>")

    rows = "".join(qcard(i) for i in items)
    can_decide = publishing.is_reviewer(user)
    can_edit = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["editor"]
    # Newest first, grouped under the request that made them: the oldest-first list hid a fresh
    # request's drafts behind the first 100 old ones.
    drafts = q("""SELECT d.id, d.kind, d.channel, d.subject, d.body, d.compliance, d.created_at,
                         d.batch_id, b.topic AS batch_topic, b.created_at AS batch_at,
                         c.name, c.email
                    FROM drafts d LEFT JOIN contacts c ON c.id = d.contact_id
                    LEFT JOIN content_batches b ON b.id = d.batch_id
                   WHERE d.status = 'pending'
                ORDER BY COALESCE(b.created_at, d.created_at) DESC, d.batch_id, d.created_at DESC
                   LIMIT 200""")
    drafts_total = one("SELECT count(*) AS n FROM drafts WHERE status = 'pending'")["n"]
    cards = []
    group = object()
    for d in drafts:
        key = d["batch_id"] or ("single", d["created_at"].date())
        if key != group:
            group = key
            head = (f'Request: {esc((d["batch_topic"] or "")[:100])} · {d["batch_at"]:%m-%d %H:%M}'
                    if d["batch_id"] else f'Other drafts · {d["created_at"]:%Y-%m-%d}')
            anchor = f' id="batch-{d["batch_id"]}"' if d["batch_id"] else ""
            cards.append(f'<h3{anchor} style="margin:14px 0 6px">{head}</h3>')
        comp = d["compliance"] or {}
        warn = "".join(f"<li>{esc(w.get('rule'))}: {esc(w.get('match'))}</li>"
                       for w in comp.get("warnings", []))
        who = (f" · to {esc(d['name'] or '')} &lt;{esc(d['email'])}&gt;" if d["email"] else "")
        buttons = ('<button name=action value=approve class=ok>Approve</button> '
                   '<button name=action value=reject class=bad>Reject</button>'
                   if can_edit else '<span class=muted>An editor decides drafts.</span>')
        if can_edit and d["channel"] in VIDEO_SCRIPT_CHANNELS:
            buttons += (f' <button formaction="/admin/pipeline/draft/{d["id"]}/video" '
                        f'class=ok>Make the video from this script →</button>')
        cards.append(
            f'<details class=card><summary><span class=pill>{esc(d["channel"])}</span> '
            f'<b>{esc((d["subject"] or d["body"] or "")[:90])}</b> '
            f'<span class=muted>#{d["id"]} · {esc(d["kind"])}{who} · '
            f'{d["created_at"]:%m-%d %H:%M}</span></summary>'
            f'<form method=post action="/approvals/{d["id"]}" style="margin-top:8px">'
            f'<input name=subject value="{esc(d["subject"] or "")}" style="width:100%">'
            f'<textarea name=body rows=8 style="width:100%">{esc(d["body"])}</textarea>'
            + (f'<ul class=muted>{warn}</ul>' if warn else "")
            + f'{buttons}</form></details>')
    body = f"""<p class=lede>Everything waiting for a decision, in one place. Every item has
already passed the compliance check (risk disclaimers, no return promises); edits are re-checked
when approved. Approved social posts publish at their scheduled time, or straight away if none is
set. {"" if can_decide else "<b>Approving social posts needs the manager role.</b>"}</p>
<div class=kpis>{_kpi(len(items), "social posts waiting", "#posts", "hot" if items else "")}
{_kpi(drafts_total, "drafts waiting", "#drafts", "hot" if drafts_total else "")}</div>
<div class=sec id=posts><h2>Social posts <span class=muted>({len(items)})</span></h2>
<a href="/admin/publishing">Bulk approve &amp; history →</a></div>
{f"<div class=qgrid>{rows}</div>" if rows else
 '<div class=empty>No social posts are waiting. New ones appear here as soon as they are made '
 '— <a href="/admin/pipeline/create">create one</a>.</div>'}
<div class=sec id=drafts><h2>Copy, email, outreach and long-form drafts <span class=muted>({drafts_total}{f", newest {len(drafts)} shown" if drafts_total > len(drafts) else ""})</span></h2></div>
<p class=muted style="margin-top:-4px">Newest first, grouped by the request that made them.</p>
{"".join(cards) or '<div class=empty>No drafts are waiting.</div>'}"""
    return _page("Review", "review", body, user, org_id)


@router.post("/admin/pipeline/draft/{draft_id}/video")
async def pipeline_draft_to_video(draft_id: int, request: Request,
                                  user=Depends(require_viewer)):
    """Turn a video-script draft into a video project. The draft (as edited in the form) becomes
    the brief; the narration written from it waits on the video page for approval, and approving
    it makes the video."""
    from . import video

    org_id = require_org()
    if ROLE_RANK.get(user["role"], 0) < ROLE_RANK["editor"]:
        raise HTTPException(403, "An editor turns drafts into videos.")
    d = one("SELECT id, channel, subject, body, status FROM drafts WHERE id = %s", (draft_id,))
    if d is None or d["channel"] not in VIDEO_SCRIPT_CHANNELS or d["status"] != "pending":
        raise HTTPException(404, "No pending video-script draft with that id.")
    form = await request.form()
    body = str(form.get("body") or d["body"] or "").strip()
    title = str(form.get("subject") or d["subject"] or "").strip()
    kind = {"youtube": "YouTube video outline", "youtube_short": "Short script",
            "reels": "Reel script"}[d["channel"]]
    project = video.create_project(
        org_id=org_id, topic=title[:300], pillar="educational", created_by=user["id"],
        direction=f"Base this video on the approved {kind} below. Keep its hook, beats and "
                  f"examples; expand it into the full narration and make the Short from its "
                  f"strongest moment.\n\n{body}"[:video.MAX_DIRECTION_CHARS],
        approve_script=True)
    q("""UPDATE drafts SET status = 'approved', body = %s, subject = %s, decided_at = now(),
                           decided_by = %s, reviewer_note = %s WHERE id = %s""",
      (body, title, user["id"], f"Made into video project #{project['id']}", draft_id))
    audit("draft_to_video", f"draft #{draft_id}", f"video project #{project['id']}")
    return RedirectResponse(
        f"/admin/video/{project['id']}?msg=" + quote_plus(
            "Video project started from the draft. The script is being written (about a "
            "minute); approve it here and the video is made straight away."), 303)


# =============================================================================== 4. publish

@router.get("/admin/pipeline/publish", response_class=HTMLResponse)
def pipeline_publish(user=Depends(require_viewer)):
    org_id = require_org()
    states = platform_states(org_id)

    def mode_chip(st: dict) -> str:
        if st["manual"]:
            dot, note = "man", "manual"
        elif st["ready"]:
            dot, note = "ok", "automatic"
        else:
            dot, note = "", "off"
        why = "" if st["ready"] else (st["detail"] or "")[:300]
        return (f"<a class=chipc href='/admin/pipeline/setup#sec-{esc(st['key'])}' "
                f"title='{esc(st['label'])} · {len(st['usable'])} destination(s). {esc(why)}'>"
                f"<span class='dot {dot}'></span><span class=nm>{esc(_short(st['label']))}</span>"
                f"<em>{note}</em></a>")

    auto = [st for st in states if st["ready"] and not st["manual"]]
    manual = [st for st in states if st["manual"]]
    off = [st for st in states if not st["ready"] and not st["manual"]]
    off_rows = "".join(
        f"<tr><td>{esc(_short(st['label']))}</td>"
        f"<td class=muted>{esc((st['detail'] or '')[:220])}</td></tr>" for st in off)

    upcoming = q("""SELECT t.id, t.item_id, t.platform, t.status, t.scheduled_at, i.title
                      FROM social_platform_targets t JOIN social_content_items i ON i.id = t.item_id
                     WHERE t.org_id = %s AND t.status IN ('approved','scheduled','publishing')
                  ORDER BY t.scheduled_at NULLS FIRST LIMIT 50""", (org_id,))
    events, day = [], object()
    for t in upcoming:
        d = t["scheduled_at"].strftime("%a %d %b") if t["scheduled_at"] else "Next scheduler run"
        if d != day:
            day = d
            events.append(f"<div class=day>{esc(d)}</div>")
        tm = (t["scheduled_at"].strftime("%H:%M") + " UTC") if t["scheduled_at"] else "asap"
        end = (f"<a href='/admin/social/export/{t['id']}'>manual pack →</a>"
               if t["platform"] not in publishing.CONNECTORS
               else "<span class=muted>automatic</span>")
        events.append(
            f"<div class=ev><span class=tm>{tm}</span>"
            f"<span class=pill>{esc(_short(_platform_label(t['platform'])))}</span>"
            f"<a class=it href='/admin/publishing/{t['item_id']}'>"
            f"{esc((t['title'] or '(untitled)')[:80])}</a>"
            f"<span class=end><span class='pill {'warn' if t['status'] == 'publishing' else ''}'>"
            f"{esc(t['status'])}</span> {end}</span></div>")

    failed = q("""SELECT t.id, t.item_id, t.platform, t.last_error, t.updated_at, i.title
                    FROM social_platform_targets t JOIN social_content_items i ON i.id = t.item_id
                   WHERE t.org_id = %s AND t.status = 'failed'
                ORDER BY t.updated_at DESC LIMIT 30""", (org_id,))
    fail_cards = "".join(
        f"<div class='card failc' style='padding:12px 16px;margin-bottom:8px'>"
        f"<div class=meta style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>"
        f"<span class='pill bad'>{esc(_short(_platform_label(t['platform'])))}</span>"
        f"<a href='/admin/publishing/{t['item_id']}'><b>{esc((t['title'] or '(untitled)')[:80])}</b></a>"
        f"<span class=muted style='margin-left:auto;font-size:13px'>{_when(t['updated_at'])}</span></div>"
        f"<div class=err>{esc((t['last_error'] or 'No error text was recorded.')[:400])}</div>"
        f"<div style='margin-top:8px'><a href='/admin/publishing/{t['item_id']}'>Open and retry →</a></div>"
        f"</div>" for t in failed)

    body = f"""<p class=lede>Approved posts go out on their own at the scheduled time; the
scheduler runs every few minutes. Platforms without a posting API (WhatsApp Channels, TradingView,
and Reddit until it grants API access) go to <a href="/admin/social/manual-queue">Manual posting</a>
with the text copied and media attached, ready to paste. Drag to reschedule on the
<a href="/admin/social/calendar">Calendar</a>.</p>
<div class=kpis>{_kpi(len(upcoming), "going out next", "#next", "hot" if upcoming else "")}
{_kpi(len(failed), "failed", "#failed", "bad" if failed else "")}
{_kpi(len(auto), "platforms posting automatically", "#modes")}
{_kpi(len(manual), "platforms in the manual queue", "/admin/social/manual-queue")}</div>
<div class=sec id=next><h2>Going out next</h2><a href="/admin/social/calendar">Calendar →</a></div>
{f"<div class=tl>{''.join(events)}</div>" if events else
 '<div class=empty>Nothing approved is waiting. Approve posts on the '
 '<a href="/admin/pipeline/review">Review</a> step and they appear here.</div>'}
<div class=sec id=failed><h2>Failed</h2></div>
{fail_cards or '<div class=empty>No failures.</div>'}
<p class=muted>Retry a failure from the item page after fixing what the error names (often a
credential on the <a href="/admin/pipeline/setup">Setup</a> step).</p>
<div class=card id=modes style="margin-top:20px"><div class=sec style="margin-top:0">
<h3>How each platform posts</h3><a href="/admin/pipeline/setup#platforms">Setup →</a></div>
<div class=chips>{"".join(mode_chip(st) for st in auto + manual + off)}</div>
{f'<details style="margin-top:14px"><summary class=muted>Why {len(off)} platform(s) are off</summary>'
 f'<table style="margin-top:8px">{off_rows}</table></details>' if off else ""}</div>"""
    return _page("Publish", "publish", body, user, org_id)


# =============================================================================== 5. results

@router.get("/admin/pipeline/results", response_class=HTMLResponse)
def pipeline_results(user=Depends(require_viewer)):
    org_id = require_org()
    per = q("""SELECT platform, count(*) AS n FROM social_platform_targets
                WHERE org_id = %s AND status = 'published'
                  AND published_at > now() - interval '30 days'
             GROUP BY platform ORDER BY n DESC""", (org_id,))
    total = sum(r["n"] for r in per)
    week = one("""SELECT count(*) AS n FROM social_platform_targets
                   WHERE org_id = %s AND status = 'published'
                     AND published_at > now() - interval '7 days'""", (org_id,))["n"]
    top = per[0]["n"] if per else 1
    bars = "".join(
        f"<div><span>{esc(_short(_platform_label(r['platform'])))}</span>"
        f"<i style='width:{max(2, round(100 * r['n'] / top))}%'></i><b>{r['n']}</b></div>"
        for r in per)
    recent = q("""SELECT t.platform, t.published_at, t.external_url, t.item_id, i.title
                    FROM social_platform_targets t JOIN social_content_items i ON i.id = t.item_id
                   WHERE t.org_id = %s AND t.status = 'published'
                ORDER BY t.published_at DESC NULLS LAST LIMIT 50""", (org_id,))
    events, day = [], object()
    for t in recent:
        d = t["published_at"].strftime("%a %d %b") if t["published_at"] else "Earlier"
        if d != day:
            day = d
            events.append(f"<div class=day>{esc(d)}</div>")
        events.append(
            f"<div class=ev><span class=tm>"
            f"{t['published_at'].strftime('%H:%M') if t['published_at'] else ''}</span>"
            f"<span class='pill ok'>{esc(_short(_platform_label(t['platform'])))}</span>"
            f"<a class=it href='/admin/publishing/{t['item_id']}'>"
            f"{esc((t['title'] or '(untitled)')[:80])}</a><span class=end>"
            + (f"<a href='{esc(t['external_url'])}' target=_blank rel=noopener>view post ↗</a>"
               if t["external_url"] else "") + "</span></div>")
    body = f"""<div class=kpis>{_kpi(total, "published in 30 days", "", "hot" if total else "")}
{_kpi(week, "published in 7 days")}
{_kpi(len(per), "platforms reached")}
{_kpi("→", "engagement and clicks", "/admin/social/analytics")}</div>
<div class=grid2>
<div class=card><div class=sec style="margin-top:0"><h3>Published, last 30 days</h3></div>
{f"<div class=bars>{bars}</div>" if bars else
 '<div class=empty>Nothing published in the last 30 days.</div>'}</div>
<div><div class=sec style="margin-top:0"><h3>Recent posts</h3>
<a href="/admin/social/analytics">Analytics →</a></div>
{f"<div class=tl>{''.join(events)}</div>" if events else '<div class=empty>No posts yet.</div>'}</div>
</div>
<p class=muted>Engagement and clicks per post are on the
<a href="/admin/social/analytics">Analytics</a> tab.</p>
<div class=card style="margin-top:12px"><b>What the AI learned</b>
<p class=muted style="margin:4px 0 8px">Real results from every platform become a playbook the
generators follow for the next posts.</p>
<a class=btn href="/admin/pipeline/results/learning">See what it learned &rarr;</a></div>"""
    return _page("Results", "results", body, user, org_id)
