"""Results → What the AI learned: the feedback loop, made visible and controllable.

Per platform: whether its posts report figures (and why not, when they do not), how many are
scored, the playbook the generators currently follow with the evidence for each guideline, a
pause switch and "relearn now". Below that, a form to type in the results of posts made by hand,
where no platform API can report them.
"""
from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import feedback
from .auth import audit
from .orgs import require_org
from .common import require_admin, require_viewer
from .db import one, q
from .ui import esc

router = APIRouter()

#: The figures a person can type in for a hand-posted target, in the vocabulary scoring reads.
MANUAL_FIELDS = (("impressions", "Impressions / views"), ("likes", "Likes / reactions"),
                 ("comments", "Comments"), ("shares", "Shares / reposts"), ("saves", "Saves"),
                 ("clicks", "Link clicks"))


def _platform_rows(org_id: int) -> list[dict]:
    return q("""
        SELECT t.platform,
               count(*) AS published,
               count(*) FILTER (WHERE m.available) AS with_figures,
               max(m.unavailable_reason) FILTER (WHERE NOT m.available) AS why_not,
               (SELECT count(*) FROM content_performance cp
                 WHERE cp.org_id = %s AND cp.platform = t.platform
                   AND cp.percentile IS NOT NULL) AS scored
          FROM social_platform_targets t
     LEFT JOIN LATERAL (SELECT available, unavailable_reason FROM social_post_metrics mm
                         WHERE mm.target_id = t.id ORDER BY collected_at DESC LIMIT 1) m ON true
         WHERE t.org_id = %s AND t.status = 'published'
           AND t.published_at > now() - make_interval(days => %s)
      GROUP BY t.platform ORDER BY count(*) DESC""",
             (org_id, org_id, feedback.WINDOW_DAYS))


def _effect(org_id: int) -> str:
    """Do posts made with a playbook beat posts made without one? Shown once both exist."""
    rows = q("""SELECT (playbooks <> '{}'::jsonb) AS learned, count(*) AS n,
                       round(avg(percentile), 1) AS avg
                  FROM content_performance
                 WHERE org_id = %s AND percentile IS NOT NULL
              GROUP BY 1""", (org_id,))
    by = {bool(r["learned"]): r for r in rows}
    if True not in by or False not in by or by[True]["n"] < 3:
        return ('<p class=muted>Once posts made with a playbook have results, this shows '
                'whether they beat the posts made before it.</p>')
    a, b = by[True], by[False]
    delta = float(a["avg"]) - float(b["avg"])
    tone = "ok" if delta > 0 else "bad"
    return (f'<p><span class="pill {tone}">{delta:+.1f} percentile points</span> Posts made '
            f'with a playbook average the {float(a["avg"]):.0f}th percentile ({a["n"]} posts) '
            f'against {float(b["avg"]):.0f}th for posts made without ({b["n"]}).</p>')


def _manual_targets(org_id: int) -> list[dict]:
    return q("""SELECT t.id, t.platform, t.title, left(coalesce(t.body, ''), 140) AS body,
                       t.published_at, d.destination_name
                  FROM social_platform_targets t
                  JOIN social_destinations d ON d.id = t.destination_id AND d.org_id = t.org_id
                 WHERE t.org_id = %s AND t.status = 'published'
                   AND d.connection_mode = 'manual'
                   AND t.published_at > now() - interval '60 days'
                   AND NOT EXISTS (SELECT 1 FROM social_post_metrics m
                                    WHERE m.target_id = t.id AND m.available)
              ORDER BY t.published_at DESC LIMIT 20""", (org_id,))


@router.get("/admin/pipeline/results/learning", response_class=HTMLResponse)
def learning_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    from .pipeline import _is_admin, _page

    org_id = require_org()
    admin = _is_admin(user)
    cards = []
    for row in _platform_rows(org_id):
        platform = row["platform"]
        book = one("""SELECT * FROM content_playbooks
                       WHERE org_id = %s AND platform = %s AND active""", (org_id, platform))
        need = max(0, feedback.MIN_POSTS - int(row["scored"] or 0))
        status = ""
        if not row["with_figures"]:
            status = (f'<div class=warnbox>No figures from {esc(platform)} yet'
                      + (f': {esc(str(row["why_not"])[:200])}' if row["why_not"] else ".")
                      + "</div>")
        if book:
            items = "".join(f"<li><b>{esc(g['guideline'])}</b><br><span class=muted "
                            f"style='font-size:12px'>{esc(g['evidence'])}</span></li>"
                            for g in book["guidelines"])
            state = ('<span class="pill bad">paused</span>' if book["paused"] else
                     '<span class="pill ok">in use</span>')
            controls = ""
            if admin:
                controls = (
                    f'<form method=post action="/admin/pipeline/results/learning/{esc(platform)}'
                    f'/pause" style="display:inline"><input type=hidden name=paused value='
                    f'"{"0" if book["paused"] else "1"}"><button class="btn ghost">'
                    f'{"Resume" if book["paused"] else "Pause"} learning</button></form> ')
            body = (f'<div class=muted style="font-size:12px">Playbook v{book["version"]} · '
                    f'{book["sample_size"]} posts · written by {esc(book["written_by"])} · '
                    f'ranked by {esc((book["stats"] or {}).get("basis") or "")} · '
                    f'{book["created_at"]:%d %b %H:%M} UTC {state}</div>'
                    f'<ol style="margin:8px 0 0 18px">{items}</ol>{controls}')
        elif need:
            body = (f'<p class=muted>{int(row["scored"] or 0)} of {feedback.MIN_POSTS} scored '
                    f'posts needed before a playbook is written ({need} to go). Posts are scored '
                    f'{feedback.SCORE_AFTER_HOURS} h after publishing.</p>')
        else:
            body = '<p class=muted>Enough posts; the next sweep writes the playbook.</p>'
        relearn = (f'<form method=post action="/admin/pipeline/results/learning/'
                   f'{esc(platform)}/relearn" style="display:inline"><button class="btn ghost">'
                   f'Relearn now</button></form>') if admin and not need else ""
        cards.append(f"""<div class=card style="margin:10px 0">
<div class=row style="justify-content:space-between;align-items:baseline">
<h3 style="margin:0">{esc(platform)}</h3>
<span class=muted style="font-size:12px">{row['published']} published · {row['with_figures']}
with figures · {row['scored']} scored</span></div>{status}{body} {relearn}</div>""")

    manual = _manual_targets(org_id)
    manual_html = ""
    if manual:
        rows = []
        for t in manual:
            inputs = "".join(f'<label style="font-size:12px">{esc(label)}<br><input '
                             f'name="{k}" type=number min=0 style="width:110px"></label> '
                             for k, label in MANUAL_FIELDS)
            rows.append(f"""<form method=post action="/admin/pipeline/results/learning/manual/{t['id']}"
 class=card style="margin:8px 0"><div><b>{esc(t['platform'])}</b> · {esc(t['destination_name'])}
 · {t['published_at']:%d %b}</div><div class=muted style="font-size:12px">{esc(t['title'] or t['body'])}</div>
 <div class=row style="gap:8px;flex-wrap:wrap;margin-top:6px">{inputs}
 <button class="btn">Save results</button></div></form>""")
        manual_html = ("<h2>Results of posts made by hand</h2><p class=muted>No API reports "
                       "these. Type in what the platform shows (leave a box empty if it does not "
                       "show that figure) and they count like any other result.</p>"
                       + "".join(rows))

    flash = (f'<div class=flash>{esc(msg)}</div>' if msg else "") + \
        (f'<div class=warnbox>{esc(error)}</div>' if error else "")
    on = feedback.enabled()
    body = f"""{flash}
<p>Every published post's real results are collected per platform, ranked against the same
platform's other posts, and turned into a playbook that the text, carousel and video generators
follow. Guidelines are checked against the compliance and brand rules before they are used, and
never override the news-led structure, the sources, the VyomQuant advertisement or the
disclaimer.</p>
<p><span class="pill {'ok' if on else 'bad'}">{'learning on' if on else 'learning off (FEEDBACK_LOOP)'}</span></p>
<h2>Is it working?</h2>{_effect(org_id)}
<h2>Per platform</h2>
{''.join(cards) or '<div class=empty>Nothing has been published in the window yet.</div>'}
{manual_html}"""
    return _page("What the AI learned", "results", body, user, org_id)


@router.post("/admin/pipeline/results/learning/{platform}/pause")
async def pause_learning(platform: str, request: Request, user=Depends(require_admin)):
    org_id = require_org()
    form = await request.form()
    paused = str(form.get("paused") or "") == "1"
    q("UPDATE content_playbooks SET paused = %s WHERE org_id = %s AND platform = %s AND active",
      (paused, org_id, platform))
    audit("feedback_pause" if paused else "feedback_resume", platform, "", user=user)
    return RedirectResponse(f"/admin/pipeline/results/learning?msg="
                            f"{quote_plus(platform + (' paused.' if paused else ' resumed.'))}",
                            303)


@router.post("/admin/pipeline/results/learning/{platform}/relearn")
def relearn(platform: str, user=Depends(require_admin)):
    org_id = require_org()
    feedback.score_all(org_id)
    book = feedback.learn(org_id, platform)
    audit("feedback_relearn", platform, f"v{book['version']}" if book else "too few", user=user)
    if not book:
        return RedirectResponse(f"/admin/pipeline/results/learning?error="
                                f"{quote_plus('Not enough scored posts on ' + platform + ' yet.')}",
                                303)
    note = f"{platform}: playbook v{book['version']} written."
    return RedirectResponse(f"/admin/pipeline/results/learning?msg={quote_plus(note)}", 303)


@router.post("/admin/pipeline/results/learning/manual/{target_id}")
async def manual_results(target_id: int, request: Request, user=Depends(require_admin)):
    from . import social

    org_id = require_org()
    target = one("SELECT * FROM social_platform_targets WHERE id = %s AND org_id = %s",
                 (target_id, org_id))
    if target is None or target["status"] != "published":
        return RedirectResponse("/admin/pipeline/results/learning?error=That+post+was+not+found.",
                                303)
    form = await request.form()
    values = {}
    for key, _ in MANUAL_FIELDS:
        raw = str(form.get(key) or "").strip()
        if raw.isdigit():
            values[key] = int(raw)
    if not values:
        return RedirectResponse("/admin/pipeline/results/learning?error="
                                "Enter+at+least+one+figure.", 303)
    social.record_metrics(target, social.Metrics(True, "entered by hand", values))
    audit("feedback_manual_results", f"target #{target_id}", str(values)[:200], user=user)
    return RedirectResponse("/admin/pipeline/results/learning?msg=Results+saved.", 303)
