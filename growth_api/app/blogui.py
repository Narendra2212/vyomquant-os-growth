"""The Blog page of the content pipeline: articles for the website, from idea to live page.

    /admin/pipeline/blog         set-up, results, writing, ideas, news stories, and every article
    /admin/pipeline/blog/{id}    one article as readers will see it, what is wrong with it, the
                                 research behind it, the editor, approval, and how it does in Google

This file is pages only. Writing is `blogwriter`, advice is `blogadvice`, and approving,
editing and publishing go through `publishing`, exactly as on the Review page, so nothing here can
skip the compliance gate or the approval step.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from markdown_it import MarkdownIt

from . import (blog, blogadvice, blogfigures, blognews, blogresearch, blogseo, blogwriter, jobs, pipeline,
               publishing, searchconsole, social)
from .auth import ROLE_RANK, audit
from .common import require_admin, require_editor, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import esc

log = logging.getLogger(__name__)
router = APIRouter()

HOME = "/admin/pipeline/blog"
SHOWN = 40

_markdown = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])

CSS = """<style>
.pipe textarea{font:inherit;line-height:1.55}
.blogset{display:grid;gap:8px;margin:0;padding:0;list-style:none}
.blogset li{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.blogset form{margin:0}
.bloglist td{vertical-align:middle}.bloglist form{display:inline-block;margin:2px 0}
@media (max-width:640px){.bloglist .when{display:none}}
.tablewrap{overflow-x:auto}
.paper{max-width:720px;line-height:1.7;overflow-wrap:anywhere}
.paper h2{font-size:21px;margin:28px 0 8px}.paper h3{font-size:17px}
.paper pre{overflow-x:auto;background:var(--chip);padding:12px;border-radius:8px}
.paper table{display:block;overflow-x:auto}.paper blockquote{margin:12px 0;padding-left:14px;border-left:3px solid var(--line)}
.deck{display:flex;gap:12px;overflow-x:auto;padding:0 0 10px;margin:0 0 20px;list-style:none}
.deck li.slide{flex:0 0 270px;min-height:220px;box-sizing:border-box;padding:16px;border:1px solid var(--line);
  border-top:3px solid var(--accent);border-radius:8px;background:var(--panel);line-height:1.5}
.deck h3{margin:4px 0 8px;font-size:17px}.deck p{margin:0 0 8px}.deck ul{margin:0;padding-left:18px}
.deck .fig{font-size:30px;font-weight:750;color:var(--accent);line-height:1.15}
.deck .cols{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.field{display:block;margin-top:12px}
.paper figure{margin:20px 0;max-width:560px}.paper figure img{display:block;width:100%;height:auto;border:1px solid var(--line);border-radius:4px}
.paper figcaption{font-size:14px;color:var(--muted);margin-top:6px}
.checks{list-style:none;margin:0;padding:0;display:grid;gap:6px}.checks li{display:flex;gap:10px;align-items:baseline}
.checks .dot{flex:none}
</style>"""


def _back(where: str, msg: str = "", error: str = "") -> RedirectResponse:
    key, text = ("error", error) if error else ("msg", msg)
    path, _, anchor = where.partition("#")
    return RedirectResponse(f"{path}?{key}={quote_plus(text[:400])}" + (f"#{anchor}" if anchor else ""),
                            303)


def _reason(exc: Exception) -> str:
    return str(getattr(exc, "detail", None) or exc) or type(exc).__name__


def _can(user, role: str) -> bool:
    return ROLE_RANK.get(user["role"], 0) >= ROLE_RANK[role]


def _own_org() -> int:
    """This organisation, if it is the one that writes for the website."""
    org = require_org()
    if org != blog.org_id():
        raise HTTPException(404, "This workspace does not publish to the VyomQuant website.")
    return org


# ---------------------------------------------------------------------------------------------
# the overview
# ---------------------------------------------------------------------------------------------

def _articles(org: int) -> list[dict]:
    return q("""SELECT t.id, t.item_id, t.org_id, t.title, t.body, t.tags, t.options, t.status,
                       t.updated_at,
                       d.response_metadata->>'live_at' AS live_at,
                       d.response_metadata->>'late_at' AS late_at
                  FROM social_platform_targets t
                  JOIN social_content_items i ON i.id = t.item_id
                  LEFT JOIN social_platform_post_data d ON d.target_id = t.id AND d.sequence = 0
                 WHERE t.org_id = %s AND t.platform = 'blog' AND t.status <> 'cancelled'
                   AND NOT EXISTS (
                       SELECT 1 FROM social_platform_targets n
                         JOIN social_platform_post_data nd ON nd.target_id = n.id AND nd.sequence = 0
                        WHERE n.platform = 'blog' AND n.id > t.id AND n.status = 'published'
                          AND nd.response_metadata->>'live_at' IS NOT NULL
                          AND (n.options->>'revises')::bigint
                              = coalesce((t.options->>'revises')::bigint, t.id))
                 ORDER BY t.updated_at DESC LIMIT %s""", (org, SHOWN))


def state_of(target: dict) -> tuple[str, str]:
    """Where an article is, in words, with the colour of its label."""
    status = target["status"]
    if status == "published":
        if target.get("live_at"):
            return "Live on the website", "ok"
        return ("Not on the website yet. It is late", "bad") if target.get("late_at") \
            else ("Handed to the website", "warn")
    return {"approved": ("Approved, not published", "warn"), "scheduled": ("Scheduled", "warn"),
            "publishing": ("Publishing", "warn"), "failed": ("Publishing failed", "bad"),
            "blocked": ("Publishing was blocked", "bad"),
            "changes_requested": ("Needs changes", "warn")}.get(status, ("To review", ""))


def _score(target: dict) -> str:
    verdict = (target.get("options") or {}).get("review") or {}
    if verdict.get("score") is None:
        return '<span class=muted>not scored</span>'
    stale = verdict.get("of") != blogwriter.fingerprint(blog.article_of(target))
    tone = "warn" if stale or verdict["score"] < blogwriter.MIN_SCORE else "ok"
    return (f'<span class="pill {tone}">{verdict["score"]:g} of 10</span>'
            + (' <span class=muted>before edits</span>' if stale else ""))


def _setup(user, org: int) -> tuple[str, bool]:
    """What has to be on for an article to be written and to reach the website."""
    admin = _can(user, "admin")
    dest = next((d for d in social.list_destinations(org) if d["platform"] == "blog"), None)
    connected = bool(dest) and dest["status"] in social.PUBLISHABLE_STATUS
    model = bool(os.getenv("XAI_API_KEY", "").strip())
    setup = '<a href="/admin/pipeline/setup">Open Setup</a>' if admin else "Ask an administrator."
    connect = (f'<form method=post action="{HOME}/connect"><button>Connect the website</button></form>'
               if admin and blog.enabled() else "" if blog.enabled() else
               "Switch publishing on first." if admin else "Ask an administrator.")
    steps = [(model, "AI writing is ready", "AI writing has no key", setup),
             (blog.enabled(), "Publishing to the website is on",
              "Publishing to the website is off (VyomQuant blog)", setup),
             (connected, "The website is connected", "The website is not connected", connect)]
    if all(done for done, *_ in steps):
        return "", True
    rows = "".join(f'<li><span class="dot {"ok" if done else "bad"}"></span>'
                   f'<span>{esc(yes if done else no)}</span>{"" if done else act}</li>'
                   for done, yes, no, act in steps)
    return (f'<div class=card><h2 style="margin-top:0">Before the first article</h2>'
            f'<ul class=blogset>{rows}</ul></div>'), model and connected


def _write_form(ready: bool, article_type: str = "explainer", topic: str = "") -> str:
    options = "".join(f'<option value="{key}"{" selected" if key == article_type else ""}>'
                      f'{esc(t[0])}: {esc(t[1])}</option>' for key, t in blogwriter.TYPES.items())
    return f"""<div class=card id=write><h2 style="margin-top:0">Write an article</h2>
<form method=post action="{HOME}/write">
  <label class=field for=article_type>Kind of article</label>
  <select name=article_type id=article_type>{options}</select>
  <label class=field for=topic>The question it answers</label>
  <input name=topic id=topic required minlength=8 maxlength=300 value="{esc(topic)}"
         placeholder="{esc(blogwriter.TYPES['explainer'][2])}">
  <label class=field for=notes>Points to include (optional)</label>
  <textarea name=notes id=notes rows=3 maxlength=3000></textarea>
  <p><label class=chk><input type=checkbox name=slides value=1 checked> Slides above the text</label></p>
  <button{"" if ready else " disabled"}>Write the article</button>
  <p class=muted style="margin-bottom:0">It is researched, written section by section, edited against
  ten-point scores, revised and illustrated. Then it waits here for you. This takes some minutes and
  you get a notification. {"It searches the web and checks each source." if blogresearch.web_enabled() else
  "Web research is off, so it uses general knowledge and lists no sources. An administrator can turn it on in Setup."}</p>
</form></div>"""


def _news(org: int, ready: bool, picked: int | None) -> str:
    from .crypto_news import config
    if not config.enabled():
        body = ('<div class=empty>Crypto News is switched off, so there are no stories to write '
                'from.</div>')
    else:
        stories = blognews.eligible(org)
        stories.sort(key=lambda s: s["id"] != picked)
        body = "".join(f"""<div style="padding:12px 0;border-top:1px solid var(--line)">
  <a href="/admin/crypto-news/stories/{s['id']}"><b>{esc(s['primary_title'])}</b></a>
  <div class=muted>{esc(", ".join((s['publishers'] or [])[:5]))} · {esc(s['verification_status'])}
  · {esc(pipeline._when(s['latest_seen_at']))}</div>
  <form method=post action="{HOME}/news/{s['id']}" style="margin-top:8px">
  <button class=ghost{"" if ready else " disabled"}>Write this story</button></form></div>"""
                       for s in stories) or (
            '<div class=empty>No story qualifies right now. A story needs reports from two '
            'independent publishers and a verified or corroborated status, and the latest report '
            'must be under three days old. <a href="/admin/crypto-news">Open Crypto News</a></div>')
        if picked and all(s["id"] != picked for s in stories):
            why = blognews.story_problem(blognews.get_story(picked, org)) or \
                "It already has an article, or only one independent publisher reported it."
            body = f'<div class=warnbox>That story cannot be an article now. {esc(why)}</div>' + body
    return f"""<div class=card id=news><h2 style="margin-top:0">Write from the news</h2>
<p class=muted>The article uses only what the publishers reported, names them and links to them. A
person always approves it.</p>{body}</div>"""


def _requests(org: int, user) -> str:
    rows = q("""SELECT * FROM blog_requests
                 WHERE org_id = %s AND (status IN ('queued', 'writing')
                       OR status = 'failed' AND updated_at > now() - interval '7 days')
                 ORDER BY id DESC LIMIT 12""", (org,))
    if not rows:
        return ""
    label = {"queued": ("Waiting to be written", "warn"), "writing": ("Being written", "warn"),
             "failed": ("Not written", "bad")}

    def actions(row) -> str:
        if row["status"] != "failed" or not _can(user, "editor"):
            return ""
        return "".join(f'<form method=post action="{HOME}/request/{row["id"]}/{act}">'
                       f'<button class=ghost>{word}</button></form> '
                       for act, word in (("retry", "Try again"), ("dismiss", "Remove")))
    lines = "".join(
        f'<tr><td><b>{esc(r["topic"])}</b><div class=muted>'
        f'{"New version. " if r["target_id"] or r["revises"] else ""}{esc(blogwriter.label_of(r["article_type"]))}'
        f'{". " + esc(r["detail"]) if r["detail"] else ""}</div></td>'
        f'<td><span class="pill {label[r["status"]][1]}">{label[r["status"]][0]}</span></td>'
        f'<td>{actions(r)}</td></tr>' for r in rows)
    busy = any(r["status"] != "failed" for r in rows)
    refresh = "<script>setTimeout(()=>{if(!document.querySelector('#topic')?.value)location.reload()},20000)</script>"
    return (f'<h2>In progress</h2><div class="card tablewrap"><table class=bloglist>{lines}</table></div>'
            + (refresh if busy else ""))


def _ideas(org: int, user, ready: bool) -> str:
    rows = q("""SELECT * FROM blog_requests WHERE org_id = %s AND status = 'idea'
                 ORDER BY id LIMIT 30""", (org,))
    editor = _can(user, "editor")
    lines = "".join(
        f'<tr><td><b>{esc(r["topic"])}</b><div class=muted>'
        f'{esc(blogwriter.label_of(r["article_type"]))}. {esc(r["notes"])}</div></td><td>'
        + (f'<form method=post action="{HOME}/request/{r["id"]}/retry">'
           f'<button class=ghost{"" if ready else " disabled"}>Write</button></form> '
           f'<form method=post action="{HOME}/request/{r["id"]}/dismiss">'
           f'<button class=ghost>Remove</button></form>' if editor else "") + "</td></tr>"
        for r in rows)
    table = (f'<div class=tablewrap><table class=bloglist>{lines}</table></div>' if rows else
             '<div class=empty>No ideas yet.</div>')
    button = (f'<form method=post action="{HOME}/ideas"><button class=ghost>Suggest eight ideas'
              f'</button></form>' if editor else "")
    return f"""<div class=card id=ideas><div class=sec style="margin-top:0"><h2>Ideas</h2>{button}</div>
<p class=muted>A schedule with no topics of its own takes the next idea from this list.
<a href="/admin/autopilot">Open Schedules</a></p>{table}</div>"""


def _list(rows: list[dict]) -> str:
    lines = []
    for t in rows:
        label, tone = state_of(t)
        article = blog.article_of(t)
        wrong = blog.target_problems(t) if t["status"] in publishing.REVIEWABLE else []
        extras = [blog.CATEGORIES.get(article["category"], "No category")]
        extras += [f"{blogseo.word_count(article['body']):,} words"]
        extras += [f"{len(article['figures'])} pictures"] if "figures" in article else []
        extras += [f"{len(article['slides'])} slides"] if "slides" in article else []
        extras += [f"version {article['revision']}"] if "revision" in article else []
        extras += [f"{len(wrong)} to fix"] if wrong else []
        lines.append(f"""<tr><td><a href="{HOME}/{t['id']}"><b>{esc(t['title'] or 'Untitled')}</b></a>
<div class=muted>{esc(" · ".join(extras))}</div></td><td>{_score(t)}</td>
<td><span class="pill {tone}">{esc(label)}</span></td>
<td class="muted when" style="white-space:nowrap">{esc(pipeline._when(t['updated_at']))}</td></tr>""")
    if not lines:
        return '<div class=empty>No articles yet. Write the first one above.</div>'
    return ('<div class="card tablewrap"><table class=bloglist><tr><th>Article</th><th>Editor\u2019s '
            f'score</th><th>Status</th><th class=when>Changed</th></tr>{"".join(lines)}</table></div>')


def _improve_buttons(row: dict, user) -> str:
    if not _can(user, "editor"):
        return ""
    waiting = blogwriter.open_version(blog.root_of(row["target"]))
    if waiting:
        return f'<a class="btn ghost" href="{HOME}/{waiting["id"]}">Open the new version</a>'
    action = row["advice"]["action"]
    if not action:
        return ""
    word = "Improve the title" if action == "snippet" else "Improve the article"
    return (f'<form method=post action="{HOME}/{row["target"]["id"]}/improve"><button class=ghost name=action '
            f'value="{action}">{word}</button></form>')


def _change(before: int) -> str:
    return f'<div class=muted style="white-space:nowrap">was {before:,}</div>' if before else ""


def _results(org: int, user) -> str:
    """How the live articles do in Google, and what to do about it."""
    rows = blogadvice.results(org)
    state = searchconsole.state()
    if not searchconsole.enabled():
        note = ('<div class=empty>Connect Google Search Console to see which articles people find, for which '
                'searches, and what to improve. ' + ('<a href="/admin/pipeline/setup">Open Setup</a>'
                if _can(user, "admin") else "Ask an administrator.") + "</div>")
        return f'<div class=card id=results><h2 style="margin-top:0">Results in Google</h2>{note}</div>'
    read = (f"Read {pipeline._when(state['synced_at'])}. Google\u2019s figures are about three days late."
            if state["synced_at"] else "Not read yet.")
    button = (f'<form method=post action="{HOME}/results/read"><button class=ghost>Read now</button></form>'
              if _can(user, "editor") else "")
    lines = "".join(
        f"""<tr><td><a href="{HOME}/{r['target']['id']}"><b>{esc(r['target']['title'])}</b></a>
<div class=muted><b>{esc(r['advice']['title'])}.</b> {esc(r['advice']['why'])}</div></td>
<td>{r['seen']['clicks']:,}{_change(r['seen']['clicks_before'])}</td>
<td>{r['seen']['shown']:,}{_change(r['seen']['shown_before'])}</td>
<td>{f"{r['seen']['position']:.1f}" if r['seen']['position'] else "\u2013"}</td>
<td>{_improve_buttons(r, user)}</td></tr>""" for r in rows)
    table = (f'<div class=tablewrap><table class=bloglist><tr><th>Article</th><th>Visits</th><th>Shown</th>'
             f'<th>Position</th><th></th></tr>{lines}</table></div>' if rows else
             '<div class=empty>No article is on the website yet.</div>')
    error = f'<div class=badbox>{esc(state["error"])}</div>' if state["error"] else ""
    return (f'<div class=card id=results><div class=sec style="margin-top:0"><h2>Results in Google</h2>{button}</div>'
            f'<p class=muted>The last 28 days against the 28 before. {esc(read)}</p>{error}{table}</div>')


def _rules(org: int, user) -> str:
    editor = _can(user, "editor")
    rows = "".join(
        f'<li><span>{esc(r["rule"])}</span>'
        + (f'<form method=post action="{HOME}/rules/{r["id"]}/remove"><button class=ghost>Remove</button></form>'
           if editor else "") + "</li>" for r in blogwriter.rules(org))
    form = (f'<form method=post action="{HOME}/rules"><label class=field for=rule>Add a rule</label>'
            '<input name=rule id=rule required minlength=8 maxlength=300 '
            'placeholder="Explain funding rates with an 8-hour example"><p><button class=ghost>Add</button></p></form>'
            if editor else "")
    return ('<div class=card id=rules><h2 style="margin-top:0">Rules for the writer</h2>'
            '<p class=muted>The writer and the editor get these with every article. Add one when you '
            'correct the same thing twice.</p>'
            + (f"<ul class=blogset>{rows}</ul>" if rows else "<div class=empty>No rules yet.</div>") + form + "</div>")


def _what_to_post() -> str:
    kinds = [(t[0], t[1], t[2]) for t in blogwriter.TYPES.values()]
    kinds.append((*blogwriter.NEWS_TYPE, "Two publishers report a change to an exchange\u2019s fees"))
    rows = "".join(f"<tr><td><b>{esc(a)}</b></td><td>{esc(b)}</td><td class=muted>{esc(c)}</td></tr>"
                   for a, b, c in kinds)
    never = "".join(f"<li>{esc(line)}</li>" for line in blogwriter.NOT_PUBLISHED)
    return f"""<details class=card id=what><summary><b>What you can post</b></summary>
<div class=tablewrap><table><tr><th>Kind</th><th>What it is</th><th>For example</th></tr>{rows}</table></div>
<p><b>Never published</b></p><ul>{never}</ul></details>"""


@router.get("/admin/pipeline/blog", response_class=HTMLResponse)
def blog_page(user=Depends(require_viewer), msg: str = "", error: str = "", story: str = ""):
    org = require_org()
    if org != blog.org_id():
        return pipeline._page("Blog", "create", '<div class=empty>This workspace does not publish '
                              'to the VyomQuant website.</div>', user, org)
    rows = _articles(org)
    setup, ready = _setup(user, org)
    states = [state_of(t)[0] for t in rows]
    review = sum(t["status"] in publishing.REVIEWABLE for t in rows)
    on_way = sum(t["status"] in ("approved", "scheduled", "publishing", "published")
                 and not t["live_at"] for t in rows)
    kpis = "".join([pipeline._kpi(review, "To review", "#articles", "hot" if review else ""),
                    pipeline._kpi(on_way, "On the way to the website", "#articles"),
                    pipeline._kpi(states.count("Live on the website"), "Live", "#articles")])
    editor = _can(user, "editor")
    writing = (f'<div class=two>{_write_form(ready)}'
               f'{_news(org, ready, int(story) if story.isdigit() else None)}</div>'
               if editor else "")
    body = (CSS + pipeline._flash(msg, error)
            + '<p class=lede>Articles for www.vyomquant.in/blog: slides for the main points, then the '
              'full text with pictures. Nothing is published before a person approves it, unless the '
              'owner allowed a schedule to.</p>'
            + setup + f'<div class=kpis>{kpis}</div>' + _requests(org, user)
            + '<h2 id=articles>Articles</h2>' + _list(rows) + _results(org, user) + writing
            + _ideas(org, user, ready) + _rules(org, user) + _what_to_post())
    return pipeline._page("Blog", "create", body, user, org)


# ---------------------------------------------------------------------------------------------
# asking for articles
# ---------------------------------------------------------------------------------------------

@router.post("/admin/pipeline/blog/connect")
def connect_route(user=Depends(require_admin)):
    org = _own_org()
    try:
        outcome = pipeline.add_destination(org, user, "blog", place="www.vyomquant.in",
                                           name="VyomQuant blog", confirm=True, source="blog page")
    except Exception as exc:  # noqa: BLE001 -- shown to the person who pressed the button
        return _back(HOME, error=_reason(exc))
    return _back(HOME, outcome)


@router.post("/admin/pipeline/blog/write")
async def write_route(request: Request, user=Depends(require_editor)):
    org = _own_org()
    form = await request.form()
    kind = str(form.get("article_type") or "")
    topic = " ".join(str(form.get("topic") or "").split())
    if kind not in blogwriter.TYPES or len(topic) < 8:
        return _back(HOME + "#write", error="Choose a kind of article and write the question it answers.")
    blogwriter.request(org, user["id"], kind, topic, str(form.get("notes") or "").strip(),
                       slides=bool(form.get("slides")))
    audit("blog_article_requested", f"{kind}: {topic[:120]}", "")
    return _back(HOME, "The article is being written.")


@router.post("/admin/pipeline/blog/news/{story_id}")
def news_route(story_id: int, user=Depends(require_editor)):
    org = _own_org()
    if story_id not in {s["id"] for s in blognews.eligible(org, 200)}:
        return _back(HOME + "#news", error="That story does not qualify, or already has an article.")
    try:
        story = blognews.load(story_id, org)["story"]
    except ValueError as exc:
        return _back(HOME + "#news", error=str(exc))
    blogwriter.request(org, user["id"], blogwriter.NEWS, story["primary_title"], story_id=story_id)
    audit("blog_article_requested", f"news story #{story_id}", "")
    return _back(HOME, "The news article is being written.")


@router.post("/admin/pipeline/blog/ideas")
def ideas_route(user=Depends(require_editor)):
    org = _own_org()
    try:
        added = blogwriter.suggest(org, user["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("blog ideas failed: %s", exc)
        return _back(HOME + "#ideas", error=f"No ideas were added. {_reason(exc)}")
    return _back(HOME + "#ideas", f"{added} ideas added.")


@router.post("/admin/pipeline/blog/results/read")
def read_results_route(user=Depends(require_editor)):
    _own_org()
    if not searchconsole.enabled():
        return _back(HOME + "#results", error="Google Search Console is not connected.")
    # One request a minute, however often the button is pressed.
    searchconsole.request_sync(f"{datetime.now(timezone.utc):%Y%m%d%H%M}")
    return _back(HOME + "#results", "Google is being asked. Open the page again in a minute.")


@router.post("/admin/pipeline/blog/rules")
async def add_rule_route(request: Request, user=Depends(require_editor)):
    org = _own_org()
    problem = blogwriter.add_rule(org, user["id"], str((await request.form()).get("rule") or ""))
    if not problem:
        audit("blog_rule_added", "", "")
    return _back(HOME + "#rules", "" if problem else "Added. It applies from the next article.", problem)


@router.post("/admin/pipeline/blog/rules/{rule_id}/remove")
def remove_rule_route(rule_id: int, user=Depends(require_editor)):
    q("DELETE FROM blog_rules WHERE id = %s AND org_id = %s", (rule_id, _own_org()))
    audit("blog_rule_removed", f"#{rule_id}", "")
    return _back(HOME + "#rules", "Removed.")


@router.post("/admin/pipeline/blog/request/{request_id}/{action}")
def request_route(request_id: int, action: str, user=Depends(require_editor)):
    org = _own_org()
    if action not in ("retry", "dismiss"):
        raise HTTPException(404)
    # Whoever presses the button is the person the article is filed for.
    row = one("""UPDATE blog_requests SET status = %s, detail = '', updated_at = now(),
                        created_by = %s
                  WHERE id = %s AND org_id = %s AND status IN ('idea', 'failed') RETURNING *""",
              ("queued" if action == "retry" else "dismissed", user["id"], request_id, org))
    if row is None:
        return _back(HOME, error="That request was already handled.")
    if action == "retry":
        blogwriter.enqueue(row)
        return _back(HOME, "The article is being written.")
    return _back(HOME, "Removed.")


# ---------------------------------------------------------------------------------------------
# one article
# ---------------------------------------------------------------------------------------------

def _deck(slides) -> str:
    items = lambda lines: "<ul>" + "".join(f"<li>{esc(x)}</li>" for x in lines) + "</ul>"  # noqa: E731
    cards = []
    for n, s in enumerate(slides, 1):
        s = s if isinstance(s, dict) else {}
        cards.append(
            f'<li class=slide><div class=muted>{n} of {len(slides)}</div>'
            + (f'<div class=fig>{esc(s["value"])}</div>' if s.get("value") else "")
            + f'<h3>{esc(s.get("title") or "")}</h3>'
            + (f'<p>{esc(s["text"])}</p>' if s.get("text") else "")
            + (items(s["items"]) if s.get("items") else "")
            + ('<div class=cols>' + "".join(f'<div><b>{esc(c["title"])}</b>{items(c["items"])}</div>'
                                            for c in s["columns"]) + "</div>"
               if s.get("columns") else "") + "</li>")
    return f'<ol class=deck tabindex=0 aria-label="Slides">{"".join(cards)}</ol>'


def preview(article: dict) -> str:
    sources = "".join(
        f'<li><a href="{esc(s["url"])}" rel="noopener noreferrer nofollow" target=_blank>'
        f'{esc(s["title"])}</a>, {esc(s["publisher"])}'
        f'{", " + esc(s["publishedAt"]) if s.get("publishedAt") else ""}</li>'
        for s in article.get("sources") or [] if blognews.host_of(s.get("url")))
    return (f'<div class="card paper"><div class=muted>{esc(blog.CATEGORIES.get(article["category"], ""))}'
            f'</div><h1>{esc(article["title"])}</h1><p>{esc(article["excerpt"])}</p>'
            + (_deck(article["slides"]) if article.get("slides") else "")
            + _with_figures(_markdown.render(article["body"]), article.get("figures"))
            + (f"<h2>Sources</h2><ul>{sources}</ul>" if sources else "") + "</div>")


def _with_figures(html: str, figures) -> str:
    """The rendered text with a frame at each picture's place. The website's own code draws in it."""
    ready = [f for f in figures or [] if isinstance(f, dict)
             and not blogfigures.problems([{k: v for k, v in f.items() if k != "source"}], f"[[figure:{f.get('id')}]]")]
    for f in ready:
        html = html.replace(f"<p>[[figure:{f['id']}]]</p>",
                            f'<figure><img data-figure="{esc(f["id"])}" alt="{esc(f["alt"])}">'
                            f'<figcaption>{esc(f["caption"])}</figcaption></figure>', 1)
    if not ready:
        return html
    data = json.dumps(ready).replace("<", "\\u003c")
    return html + f"""<script type="application/json" id=figures>{data}</script>
<script type=module>{blogfigures.script()}
for (const figure of JSON.parse(document.getElementById('figures').textContent)) {{
  const place = document.querySelector(`[data-figure="${{figure.id}}"]`);
  // As an image, so that the styles of this page do not reach into it.
  if (place) place.src = 'data:image/svg+xml,' + encodeURIComponent(drawFigure(figure).svg);
}}</script>"""


def _checks(article: dict, brief: dict | None) -> str:
    live = {path for path in blog.link_pages() if path.startswith("/blog/")}
    checks = blogseo.check(article, brief, live - {f"/blog/{article['slug']}"})
    passed = sum(c["ok"] for c in checks)
    lines = "".join(f'<li><span class="dot {"ok" if c["ok"] else "bad"}"></span><span>'
                    f'{"" if c["ok"] else "<b>To improve:</b> "}{esc(c["label"] if c["ok"] else c["fix"])}</span></li>'
                    for c in sorted(checks, key=lambda c: c["ok"]))
    return (f'<details class=card id=seo{"" if passed == len(checks) else " open"}><summary><b>Search checklist: '
            f'{passed} of {len(checks)}</b></summary><ul class=checks style="margin-top:12px">{lines}</ul>'
            f'<p class=muted style="margin-bottom:0">These make a page easy to find and to understand. '
            f'They do not decide its rank, and they do not stop an approval.</p></details>')


def _research(brief: dict | None) -> str:
    if not brief or not brief.get("keyword"):
        return ""
    rows = [("Search phrase", brief["keyword"]), ("What the reader wants", brief.get("intent")),
            ("Also searched", ", ".join(brief.get("secondary") or []))]
    facts = "".join(f'<li>{esc(f["claim"])} <a href="{esc(f["url"])}" target=_blank rel="noopener noreferrer nofollow">'
                    f'{esc(f["publisher"])}</a><div class=muted>\u201c{esc(f["quote"])}\u201d</div></li>'
                    for f in brief.get("facts") or [] if blognews.host_of(f.get("url")))
    lists = "".join(f"<p><b>{name}</b></p><ul>{''.join(f'<li>{esc(x)}</li>' for x in brief[key])}</ul>"
                    for name, key in (("Questions people ask", "questions"), ("What other articles miss", "gaps"))
                    if brief.get(key))
    checked = (f"<p><b>Facts found on their pages</b></p><ul>{facts}</ul>" if facts else
               "<p class=muted>No outside facts were collected, so read the claims in the text with extra care.</p>")
    return ('<details class=card id=research><summary><b>Research behind it</b></summary>'
            + "".join(f"<p><b>{name}:</b> {esc(value)}</p>" for name, value in rows if value)
            + lists + checked + "</details>")


def _performance(target: dict, user) -> str:
    """How a live article does in Google, with the buttons that start its next version."""
    if not target["live_at"] or not any(t["id"] == target["id"] for t in blog.live_articles(target["org_id"])):
        return ""
    row = {"target": {**target, "live_at": datetime.fromisoformat(target["live_at"])}}
    slug = blog.article_of(target)["slug"]
    seen = blogadvice.numbers(slug)
    advice = blogadvice.advise(row["target"], seen)
    queries = searchconsole.queries_of(slug, 15)
    missing = set(blogadvice.unanswered(target, queries))
    table = "".join(f'<tr><td>{esc(x["query"])}{" <span class=pill>not in the text</span>" if x["query"] in missing else ""}'
                    f'</td><td>{x["clicks"]:,}</td><td>{x["impressions"]:,}</td><td>{x["position"]:.1f}</td></tr>'
                    for x in queries)
    waiting = blogwriter.open_version(blog.root_of(target))
    if waiting:
        buttons = f'<a class="btn ghost" href="{HOME}/{waiting["id"]}">Open the new version</a>'
    elif blog.article_of(target)["category"] == blognews.CATEGORY or not _can(user, "editor"):
        buttons = ""
    else:
        buttons = (f'<form method=post action="{HOME}/{target["id"]}/improve" class=row>'
                   f'<button class="{"" if advice["action"] == "improve" else "ghost"}" name=action value=improve>'
                   f'Improve the article</button><button class="{"" if advice["action"] == "snippet" else "ghost"}" '
                   f'name=action value=snippet>Improve the title</button></form>')
    figures = (f'{seen["clicks"]:,} visits, shown {seen["shown"]:,} times'
               + (f', position {seen["position"]:.1f}' if seen["position"] else "") + " in the last 28 days."
               if searchconsole.enabled() else "Google Search Console is not connected, so there are no figures.")
    return (f'<div class=card id=results><h2 style="margin-top:0">Results in Google</h2><p>{esc(figures)}</p>'
            + (f'<p><b>{esc(advice["title"])}.</b> {esc(advice["why"])}</p>' if searchconsole.enabled() else "")
            + (f'<div class=tablewrap><table><tr><th>Search</th><th>Visits</th><th>Shown</th><th>Position</th></tr>'
               f'{table}</table></div>' if table else "") + buttons
            + '<p class=muted style="margin-bottom:0">A new version waits for approval like any article. The page '
              'on the website stays as it is until then.</p></div>')


def _verdict(target: dict) -> str:
    verdict = (target.get("options") or {}).get("review") or {}
    if verdict.get("score") is None and not verdict.get("notes"):
        return ""
    scores = " · ".join(f"{k} {v}" for k, v in (verdict.get("scores") or {}).items())
    changes = "".join(f'<li><b>\u201c{esc(c.get("where") or "")}\u201d</b> {esc(c["problem"])} '
                      f'<span class=muted>{esc(c.get("fix") or "")}</span></li>'
                      for c in verdict.get("changes") or [])
    notes = "".join(f"<li>{esc(n)}</li>" for n in verdict.get("notes") or [])
    return f"""<div class=card><h2 style="margin-top:0">Editor\u2019s review {_score(target)}</h2>
<p class=muted>{esc(scores)}</p>
{f"<ul>{notes}{changes}</ul>" if notes or changes else "<p>Nothing left to change.</p>"}
<p class=muted style="margin-bottom:0">This is an AI review. It helps you read the article and does not
replace reading it.</p></div>"""


def _own_article(target_id: int, org: int) -> dict:
    row = one("""SELECT t.*, d.response_metadata->>'live_at' AS live_at,
                        d.response_metadata->>'late_at' AS late_at
                   FROM social_platform_targets t
                   LEFT JOIN social_platform_post_data d ON d.target_id = t.id AND d.sequence = 0
                  WHERE t.id = %s AND t.org_id = %s AND t.platform = 'blog'""", (target_id, org))
    if row is None:
        raise HTTPException(404, "No such article.")
    return row


def _decide(target: dict, item: dict, user, wrong: list[str]) -> str:
    here, status = f"{HOME}/{target['id']}", target["status"]
    if not publishing.is_reviewer(user):
        return ""

    def button(action: str, word: str, style: str = "", note: str = "") -> str:
        field = (f'<input name=note aria-label="{esc(note)}" placeholder="{esc(note)}" '
                 f'style="max-width:320px">' if note else "")
        return (f'<form method=post action="{here}/{action}" class=row>{field}'
                f'<button class="{style}">{word}</button></form>')
    if status in publishing.REVIEWABLE:
        allowed, why = publishing.can_approve(item, target, user)
        yes = (button("approve", "Approve and publish", "ok") if allowed and not wrong else
               f'<span class=muted>{esc(why if not allowed else "Fix the points above first.")}</span>')
        return f'<div class="card row">{yes}{button("cancel", "Discard", "bad")}</div>'
    if status in ("approved", "failed", "blocked"):
        return (f'<div class="card row">{button("publish", "Publish now", "ok")}'
                f'{button("cancel", "Discard", "bad")}</div>')
    if status == "scheduled":
        return (f'<div class="card row">{button("publish", "Publish now", "ok")}'
                f'<a class="btn ghost" href="/admin/publishing/{target["item_id"]}">Schedule</a>'
                f'{button("cancel", "Discard", "bad")}</div>')
    return ""


@router.get("/admin/pipeline/blog/{target_id}", response_class=HTMLResponse)
def article_page(target_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    org = _own_org()
    target = _own_article(target_id, org)
    item = publishing.get_item(target["item_id"], org)
    article = blog.article_of(target)
    label, tone = state_of(target)
    here = f"{HOME}/{target_id}"
    open_ = target["status"] not in ("published", "publishing", "cancelled")
    # `validate_target` is what approval runs, so the page and the gate cannot disagree.
    wrong = [p.message for p in publishing.validate_target(item, target)] if open_ else []
    link = (f' <a href="{esc(blog.url_of(article["slug"]))}" target=_blank rel=noopener>Open the page</a>'
            if target["live_at"] else "")
    writing = one("""SELECT id FROM blog_requests
                      WHERE target_id = %s AND status IN ('queued', 'writing')""", (target_id,))
    parts = [CSS, pipeline._flash(msg, error),
             f'<p><a href="{HOME}">\u2190 All articles</a></p>'
             f'<p><span class="pill {tone}">{esc(label)}</span>{link}</p>']
    if writing:
        parts.append('<div class=warnbox>A new version is being written. Changes you make now are '
                     'kept, and the new version is then not used.</div>')
    if wrong:
        parts.append('<div class=badbox><b>To fix before approval</b><ul>'
                     + "".join(f"<li>{esc(w)}</li>" for w in wrong) + "</ul></div>")
    if target["status"] in ("failed", "blocked") and target.get("note"):
        parts.append(f'<div class=badbox>{esc(target["note"])}</div>')
    if article["category"] == blognews.CATEGORY and open_:
        parts.append('<div class=warnbox>This is news. Open the sources and check each fact against '
                     'them before you approve.</div>')
    if open_:
        parts.append(_decide(target, item, user, wrong))
    brief = (target["options"] or {}).get("brief")
    parts += [_performance(target, user), _verdict(target), _checks(article, brief), _research(brief), "<h2>As readers will see it</h2>", preview(article)]
    if open_ and publishing.is_reviewer(user):
        parts.append(f"""<div class=card id=rewrite><h2 style="margin-top:0">Ask for a new version</h2>
<form method=post action="{here}/rewrite">
<label class=field for=instruction>What should change?</label>
<textarea name=instruction id=instruction rows=3 maxlength=2000
 placeholder="Shorten the first section and add an example with fees"></textarea>
<p><label class=chk><input type=checkbox name=slides value=1 checked> Slides above the text</label></p>
<p><label class=chk><input type=checkbox name=remember value=1> Keep to this in every future article</label></p>
<button class=ghost{" disabled" if writing else ""}>Write a new version</button></form></div>
<details class=card id=edit><summary><b>Edit it yourself</b></summary>
<form method=post action="{here}/edit">
<label class=field for=title>Title, 10 to 120 characters</label>
<input name=title id=title value="{esc(target['title'])}">
<label class=field for=body>Text, in Markdown</label>
<textarea name=body id=body rows=26>{esc(target['body'])}</textarea>
<label class=field for=tags>Tags, separated by commas</label>
<input name=tags id=tags value="{esc(", ".join(article['tags']))}">
{blog.editor_html(target)}
<p><button>Save</button></p></form></details>""")
    return pipeline._page("Article", "create", "".join(parts), user, org)


@router.post("/admin/pipeline/blog/{target_id}/edit")
async def edit_route(target_id: int, request: Request, user=Depends(require_editor)):
    org = _own_org()
    target = _own_article(target_id, org)
    if not publishing.is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot edit an article.")
    form = await request.form()
    tags = [t.strip() for t in str(form.get("tags") or "").split(",") if t.strip()]
    result = blogwriter.store(target, user, {
        "title": str(form.get("title") or ""), "body": str(form.get("body") or ""),
        "options": blog.options_from_form(target, form, tags)})
    return _back(f"{HOME}/{target_id}", "Saved. The approval was withdrawn because the text changed."
                 if result["approval_withdrawn"] else "Saved.")


@router.post("/admin/pipeline/blog/{target_id}/rewrite")
async def rewrite_route(target_id: int, request: Request, user=Depends(require_editor)):
    org = _own_org()
    target = _own_article(target_id, org)
    here = f"{HOME}/{target_id}"
    if not publishing.is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot edit an article.")
    form = await request.form()
    if target["status"] in ("published", "publishing", "cancelled"):
        return _back(here, error="This article can no longer be changed.")
    if one("SELECT 1 FROM blog_requests WHERE target_id = %s AND status IN ('queued','writing')",
           (target_id,)):
        return _back(here, error="A new version is already being written.")
    remembered = ""
    if form.get("remember"):
        problem = blogwriter.add_rule(org, user["id"], str(form.get("instruction") or ""))
        remembered = f" It was not kept as a rule. {problem}" if problem else " It is kept as a rule."
    options = target["options"] or {}
    blogwriter.request(org, user["id"], str(options.get("article_type") or "explainer"),
                       target["title"] or "Untitled", str(form.get("instruction") or "").strip(),
                       slides=bool(form.get("slides")), story_id=options.get("story_id"),
                       target_id=target_id)
    return _back(here, "A new version is being written. You get a notification when it is ready." + remembered)


@router.post("/admin/pipeline/blog/{target_id}/improve")
async def improve_route(target_id: int, request: Request, user=Depends(require_editor)):
    """Ask for the next version of a live article."""
    org = _own_org()
    target = _own_article(target_id, org)
    here, root = f"{HOME}/{target_id}", blog.root_of(target)
    action = str((await request.form()).get("action") or "")
    if action not in ("improve", "snippet"):
        raise HTTPException(400, "Choose what to improve.")
    if blog.article_of(target)["category"] == blognews.CATEGORY:
        return _back(here, error="News is not updated. Write a new article when there is more to report.")
    if not any(t["id"] == target_id for t in blog.live_articles(org)):
        return _back(here, error="Only the version that is on the website can be improved.")
    if blogwriter.open_version(root) or one(
            "SELECT 1 FROM blog_requests WHERE revises = %s AND status IN ('queued','writing')", (root,)):
        return _back(here, error="A new version is already on its way.")
    options = target["options"] or {}
    blogwriter.request(org, user["id"], str(options.get("article_type") or "explainer"), target["title"],
                       revises=root, only_snippet=action == "snippet")
    audit("blog_article_requested", f"new version of #{root}", action)
    return _back(here, "A new version is being written. You get a notification when it is ready.")


def _publish(target: dict, org: int) -> None:
    publishing.release_publish_key(target["id"])
    jobs.enqueue("publish_target", {"target_id": target["id"]}, org_id=org,
                 idempotency_key=f"publish:{target['id']}", max_attempts=4)
    audit("publish_requested", f"item #{target['item_id']}", "article queued from the Blog page")


@router.post("/admin/pipeline/blog/{target_id}/approve")
def approve_route(target_id: int, user=Depends(require_viewer)):
    org = _own_org()
    target = _own_article(target_id, org)
    here = f"{HOME}/{target_id}"
    result = publishing.approve(target["item_id"], user, target_ids=[target_id])
    if not result["approved"]:
        why = result["refused"][0]["reason"] if result["refused"] else "Nothing was waiting for approval."
        return _back(here, error=why)
    if not result["auto_published"]:
        _publish(target, org)
    return _back(here, "Approved and handed to the website. Its next collection run picks it up, checks, builds and deploys it.")


@router.post("/admin/pipeline/blog/{target_id}/publish")
def publish_route(target_id: int, user=Depends(require_viewer)):
    org = _own_org()
    target = _own_article(target_id, org)
    here = f"{HOME}/{target_id}"
    if not publishing.is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot publish.")
    if target["status"] in publishing.RETRYABLE:
        publishing.retry(target["item_id"], user, target_ids=[target_id])
    elif target["status"] in publishing.PUBLISHABLE:
        _publish(target, org)
    else:
        return _back(here, error="This article is not approved.")
    return _back(here, "Handed to the website. Its next collection run picks it up, checks, builds and deploys it.")


@router.post("/admin/pipeline/blog/{target_id}/cancel")
def cancel_route(target_id: int, user=Depends(require_viewer)):
    org = _own_org()
    target = _own_article(target_id, org)
    publishing.cancel(target["item_id"], user, target_ids=[target_id], note="Discarded on the Blog page.")
    return _back(HOME, "Discarded.")
