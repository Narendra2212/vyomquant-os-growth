"""Review with the media in front of you: watch the video, page through the slides, read each
platform's text, then approve, ask for changes, or reject -- on one page.

Everything that decides still goes through `publishing` (approve, request_changes, cancel,
edit_target): this module is the screen, not a second approval system, so the compliance gate,
the reviewer role and the audit trail are exactly what they were.

Pieces:

* `/admin/media/{id}/stream` plays a stored image or video inline. On S3 it redirects to a
  15-minute presigned URL, which S3 serves with byte ranges, so the player seeks instantly and the
  web host never proxies the file. The download route stays as it was (forced download).
* `/admin/review/{item_id}` -- "Review this post": media first, then each destination's text
  (editable), the compliance result, and the decision bar.
* Video changes: "Edit the script and re-render", "Re-render with new footage", "Reject". These
  withdraw what was filed from the old cut, so nothing stale can be approved, and the new cut is
  filed again when it is ready.
* `journey(project)`: the plain-language status a person sees on the Create and project pages.
"""
from __future__ import annotations

import logging
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import publishing, storage
from .auth import ROLE_RANK, audit
from .common import require_viewer
from .db import one, q
from .orgs import require_org
from .ui import esc

log = logging.getLogger(__name__)
router = APIRouter()

PLAYABLE = ("image/", "video/", "audio/")

#: Platforms that get the landscape long cut; every other platform gets the vertical cut.
LONG_CUT_PLATFORMS = ("youtube",)

CSS = """<style>
.rv-grid{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);gap:16px;align-items:start}
@media (max-width:900px){.rv-grid{grid-template-columns:1fr}}
.rv-media video,.rv-media img{width:100%;border-radius:10px;background:#000;display:block}
.rv-media .vertical video{max-height:70vh;width:auto;max-width:100%;margin:0 auto}
.rv-media figure{margin:0 0 14px}
.rv-media figcaption{font-size:13px;margin-top:4px}
.rv-slides{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}
.rv-bar{position:sticky;bottom:0;background:var(--card,#fff);border-top:1px solid #ddd;
  padding:10px 0;display:flex;gap:8px;flex-wrap:wrap;align-items:center;z-index:5}
.rv-steps{display:flex;gap:4px;flex-wrap:wrap;margin:6px 0 10px;padding:0;list-style:none}
.rv-steps li{font-size:12px;padding:4px 10px;border-radius:12px;background:#eef1f6;color:#667}
.rv-steps li.done{background:#e3f4e8;color:#246b3a}
.rv-steps li.now{background:#4F8CFF;color:#fff;font-weight:600}
.rv-target textarea{width:100%}
.rv-bar .bad,.rv-bar summary.bad{background:#c0392b;color:#fff;border-color:#c0392b}
.rv-bar .ok{background:#1e8e4e;color:#fff}
</style>"""


# =============================================================================== streaming

@router.get("/admin/media/{asset_id}/stream")
def stream_asset(asset_id: int, user=Depends(require_viewer)):
    """Play an image, video or audio file in the page. Same organisation check as download."""
    org_id = require_org()
    asset = one("SELECT * FROM media_assets WHERE id = %s AND org_id = %s", (asset_id, org_id))
    if asset is None:
        raise HTTPException(404, "No such media asset.")
    mime = asset["mime"] or ""
    if not mime.startswith(PLAYABLE):
        raise HTTPException(415, "Only images, video and audio play in the page; download it.")
    if storage.backend() == "s3":
        url, _why = storage.signed_url(asset["storage_key"], expires_in=900)
        if url:
            return RedirectResponse(url, status_code=307,
                                    headers={"Cache-Control": "private, no-store"})
    try:
        path = storage._local_path(asset["storage_key"])
    except storage.StorageError as exc:
        raise HTTPException(410, str(exc))
    if not path.is_file():
        raise HTTPException(410, "That file is no longer in storage.")
    # FileResponse answers byte-range requests, which is what lets a video seek.
    return FileResponse(path, media_type=mime, headers={
        "Content-Disposition": "inline", "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=600"})


# =============================================================================== media lookup

def project_of_item(item_id: int, org_id: int) -> dict | None:
    """The video project a post came from, however it was filed."""
    return one("""SELECT v.* FROM video_projects v
                   WHERE v.org_id = %s AND (
                         v.id = (SELECT video_project_id FROM social_content_items
                                  WHERE id = %s AND org_id = %s)
                      OR v.id IN (SELECT video_project_id FROM autopilot_runs
                                   WHERE org_id = %s AND (item_id = %s OR short_item_id = %s))
                      OR (v.artefacts->'filed_item_ids') @> to_jsonb(%s::bigint))
                ORDER BY v.id DESC LIMIT 1""",
               (org_id, item_id, org_id, org_id, item_id, item_id, item_id))


def media_for_items(item_ids: list[int]) -> dict[int, dict]:
    """{item_id: {"images": [...], "videos": [...], "poster": asset|None}} in album order."""
    if not item_ids:
        return {}
    rows = q("""SELECT x.item_id, a.id, a.filename, a.mime, a.bytes, a.duration_s,
                       a.width, a.height
                  FROM (SELECT ia.item_id, ia.asset_id, ia.ordinal AS o, ia.id AS j
                          FROM social_content_item_assets ia WHERE ia.item_id = ANY(%s)
                        UNION ALL
                        SELECT i.id, i.asset_id, 0, 0 FROM social_content_items i
                         WHERE i.id = ANY(%s) AND i.asset_id IS NOT NULL AND NOT EXISTS (
                               SELECT 1 FROM social_content_item_assets ia
                                WHERE ia.item_id = i.id)) x
                  JOIN media_assets a ON a.id = x.asset_id
              ORDER BY x.item_id, x.o, x.j""", (list(item_ids), list(item_ids)))
    out: dict[int, dict] = {}
    for r in rows:
        entry = out.setdefault(r["item_id"], {"images": [], "videos": [], "poster": None})
        mime = r["mime"] or ""
        if mime.startswith("video/"):
            entry["videos"].append(r)
        elif mime.startswith("image/"):
            entry["images"].append(r)
    # A video post's poster is its project's thumbnail, when there is one.
    for item_id, entry in out.items():
        if entry["videos"]:
            thumb = one("""SELECT (v.artefacts->'render'->'thumbnail'->>'asset_id')::bigint AS id
                             FROM video_projects v
                            WHERE v.main_asset_id = %s OR %s = ANY(v.short_asset_ids)
                            ORDER BY v.id DESC LIMIT 1""",
                        (entry["videos"][0]["id"], entry["videos"][0]["id"]))
            if thumb and thumb["id"]:
                entry["poster"] = {"id": thumb["id"]}
    return out


def _duration(seconds) -> str:
    s = int(float(seconds or 0))
    return f"{s // 60}:{s % 60:02d}" if s else ""


def _size(n) -> str:
    n = float(n or 0)
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB" if n else ""


def thumbs_html(entry: dict | None, item_id: int, height: int = 56) -> str:
    """A small preview for lists: slide thumbnails, or a video poster with a play mark."""
    if not entry:
        return ""
    link = f"/admin/review/{item_id}"
    if entry["videos"]:
        v = entry["videos"][0]
        poster = entry.get("poster")
        img = (f"<img src='/admin/media/{poster['id']}/stream' alt='' loading=lazy "
               f"style='height:{height}px;width:auto;border-radius:4px;vertical-align:middle'>"
               if poster else "")
        return (f"<a href='{link}' title='Watch and review' style='display:inline-flex;gap:6px;"
                f"align-items:center;text-decoration:none'>{img}<span class=pill>&#9654; video"
                f"{(' · ' + _duration(v['duration_s'])) if v['duration_s'] else ''}</span></a>")
    images = entry["images"]
    if not images:
        return ""
    return (f"<a href='{link}' title='See the slides' style='display:inline-flex;gap:3px;"
            f"vertical-align:middle'>"
            + "".join(f"<img src='/admin/media/{a['id']}/stream' alt='slide {n}' loading=lazy "
                      f"style='height:{height}px;width:auto;border-radius:4px;"
                      f"border:1px solid #ddd'>" for n, a in enumerate(images[:10], 1)) + "</a>")


def kind_label(entry: dict | None) -> str:
    if not entry:
        return "text"
    if entry["videos"]:
        d = _duration(entry["videos"][0]["duration_s"])
        return "video" + (f" · {d}" if d else "")
    n = len(entry["images"])
    return f"carousel · {n} slides" if n > 1 else ("image" if n else "text")


# =============================================================================== journey

STEPS = ("Writing script", "Script ready", "Making video", "Video ready", "Approved", "Posted")


def journey(project: dict) -> dict:
    """Where a video is, in words, and what the person should do next."""
    pid = project["id"]
    status, stage = project["status"], project["stage"]
    link = f"/admin/video/{pid}"
    if status == "cancelled":
        return {"step": -1, "label": "Rejected / cancelled", "action": "", "link": link}
    if status == "blocked":
        return {"step": -1, "label": "Needs attention", "link": link,
                "action": f"<a class=btn href='{link}'>See what stopped it →</a>"}
    if status == "awaiting_script" and (project.get("artefacts") or {}).get("engine") == \
            "storyboard":
        return {"step": 1, "label": "Storyboard ready: check the scenes", "link": link,
                "action": f"<a class=btn href='{link}#storyboard'>Review the scenes →</a>"}
    if status == "awaiting_script":
        return {"step": 1, "label": "Script ready: approve it", "link": link,
                "action": f"<a class=btn href='{link}'>Read &amp; approve the script →</a>"}
    if stage in ("research", "script", "compliance", "storyboard"):
        return {"step": 0, "label": "Writing the script (about a minute)", "action": "",
                "link": link}
    if stage in ("voiceover", "broll", "render", "seo"):
        return {"step": 2, "label": "Making the video (2-4 minutes)", "action": "", "link": link}
    filed = q("""SELECT DISTINCT t.item_id, t.status FROM social_platform_targets t
                  WHERE t.item_id IN (
                        SELECT item_id FROM autopilot_runs WHERE video_project_id = %s
                        UNION SELECT short_item_id FROM autopilot_runs WHERE video_project_id = %s
                        UNION SELECT jsonb_array_elements_text(
                                coalesce(v.artefacts->'filed_item_ids', '[]'::jsonb))::bigint
                                FROM video_projects v WHERE v.id = %s)""", (pid, pid, pid))
    statuses = {r["status"] for r in filed}
    if not filed:
        # Started on the Videos page: it is filed with the "Send to Review" card on that page.
        return {"step": 3, "label": "Video ready: watch, then send to Review", "link": link,
                "action": f"<a class=btn href='{link}#send-to-review'>Send to Review ↓</a>"}
    review_link = f"/admin/review/{filed[0]['item_id']}"
    if "published" in statuses:
        return {"step": 5, "label": "Posted", "action": "", "link": review_link}
    if statuses and statuses <= {"approved", "scheduled", "publishing", "published", "cancelled"} \
            and statuses - {"cancelled"}:
        return {"step": 4, "label": "Approved: posting", "action": "", "link": review_link}
    return {"step": 3, "label": "Video ready: watch &amp; approve", "link": review_link,
            "action": f"<a class=btn href='{review_link}'>Watch &amp; approve →</a>"}


def steps_html(j: dict) -> str:
    if j["step"] < 0:
        return (f"<ul class=rv-steps><li class=now>{j['label']}</li></ul>")
    return "<ul class=rv-steps>" + "".join(
        f"<li class='{'done' if i < j['step'] else 'now' if i == j['step'] else ''}'>{s}</li>"
        for i, s in enumerate(STEPS)) + "</ul>"


# =============================================================================== the review page

def _players(entry: dict, project: dict | None, item_targets: list[dict]) -> str:
    if not entry:
        return "<div class=card muted>This post is text only.</div>"
    parts = []
    poster = entry.get("poster")
    platforms = sorted({t["platform"] for t in item_targets})
    for v in entry["videos"]:
        vertical = bool(v["height"] and v["width"] and v["height"] > v["width"])
        shape = "Vertical 9:16" if vertical else "Landscape 16:9"
        goes = (", ".join(platforms) if platforms else
                "Shorts, Reels, TikTok, X and the rest" if vertical else "YouTube")
        poster_attr = f" poster='/admin/media/{poster['id']}/stream'" if poster else ""
        parts.append(
            f"<figure class='{'vertical' if vertical else ''}'>"
            f"<video controls playsinline preload=metadata{poster_attr} "
            f"src='/admin/media/{v['id']}/stream'></video>"
            f"<figcaption class=muted>{shape}"
            + (f" · {_duration(v['duration_s'])}" if v["duration_s"] else "")
            + (f" · {_size(v['bytes'])}" if v["bytes"] else "")
            + f" · goes to {esc(goes)} · <a href='/admin/media/{v['id']}/download'>download</a>"
            f"</figcaption></figure>")
    if entry["images"]:
        parts.append("<div class=rv-slides>" + "".join(
            f"<figure><a href='/admin/media/{a['id']}/stream' target=_blank rel=noopener>"
            f"<img src='/admin/media/{a['id']}/stream' alt='slide {n}' loading=lazy></a>"
            f"<figcaption class=muted>Slide {n} · <a href='/admin/media/{a['id']}/download'>"
            f"download</a></figcaption></figure>"
            for n, a in enumerate(entry["images"], 1)) + "</div>")
    return "".join(parts) or "<div class=card muted>No media found for this post.</div>"


def _target_card(target: dict, can_edit: bool) -> str:
    from . import media
    spec = media.PLATFORM_SPECS.get(target["platform"])
    label = spec.label if spec else target["platform"]
    dest = one("SELECT destination_name, connection_mode FROM social_destinations WHERE id = %s",
               (target["destination_id"],)) if target.get("destination_id") else None
    where = esc((dest or {}).get("destination_name") or "")
    by_hand = (dest or {}).get("connection_mode") == "manual"
    limit = f"{len(target['body'] or '')}/{spec.text_limit}" if spec and spec.text_limit else ""
    status = publishing.STATUS_LABEL.get(target["status"], target["status"])
    editable = can_edit and target["status"] not in ("published", "publishing", "cancelled")
    body = (f"""<form method=post action="/admin/review/target/{target['id']}/edit" class=stack>
<input name=title value="{esc(target['title'] or '')}" placeholder="Title (where the platform has one)">
<textarea name=body rows=5>{esc(target['body'] or '')}</textarea>
<button class=ghost>Save text</button> <span class=muted>{limit}</span></form>"""
            if editable else
            f"<div style='white-space:pre-wrap'>{esc(target['body'] or '')}</div>")
    note = (f"<div class=warnbox>{esc(target['note'])}</div>"
            if target.get("note") and target["status"] in ("changes_requested", "blocked",
                                                            "conversion_failed") else "")
    return (f"<details class='card rv-target' {'open' if editable else ''}><summary>"
            f"<b>{esc(label)}</b> <span class=muted>{where}</span> "
            f"<span class=pill>{esc(status)}</span>"
            + (" <span class=pill>post by hand</span>" if by_hand else "")
            + f"</summary>{note}{body}</details>")


def _brand_panel(asset_type: str, asset_id: int, org_id: int) -> str:
    """The promotion this asset is required to carry, and whether it still does.

    Shown to the reviewer because an edit is the easiest way to delete a mandatory promotion by
    accident: the panel names the brand, the claim and the destination, so "what must stay in
    this copy" is visible at the moment someone is changing it.
    """
    from . import brand_promotion as bp
    from .db import one as _one

    row = _one("""SELECT brand_required, brand_check, brand_cta_key, brand_cta_url, brand_claim,
                         brand_placement, brand_policy_version, brand_override_reason
                    FROM content_run_outputs
                   WHERE generated_asset_type = %s AND generated_asset_id = %s AND org_id = %s
                   ORDER BY id DESC LIMIT 1""", (asset_type, asset_id, org_id))
    if row is None or not row["brand_required"]:
        return ""
    check = row["brand_check"] or {}
    if check.get("ok"):
        state = '<span class="pill ok">brand promotion present</span>'
    elif row["brand_override_reason"]:
        state = ('<span class="pill warn">waived by an administrator</span> '
                 f'<span class=muted>{esc(str(row["brand_override_reason"])[:160])}</span>')
    else:
        state = ('<span class="pill bad">brand promotion incomplete</span> '
                 f'<span class=muted>{esc("; ".join(str(m) for m in check.get("missing") or []))[:200]}</span>')
    return f"""<div class=card style="margin-top:10px">
<h3 style="margin-top:0">Required {esc(bp.brand_name())} promotion</h3>
<p>{state}</p>
<div class=muted style="font-size:13px">This asset came from a trending news story, so it must
keep a {esc(bp.brand_name())} mention, a product context, a call to action and the approved
destination <a href="{esc(bp.site_url())}" rel="noopener noreferrer" target=_blank>{esc(bp.site_label())}</a>.
If you edit the copy, keep them. Policy {esc(str(row['brand_policy_version'] or '—'))} &middot;
CTA {esc(str(row['brand_cta_key'] or '—'))} &middot; placement
{esc(str(row['brand_placement'] or '—'))}.</div></div>"""


def _provenance_card(asset_type: str, asset_id: int, org_id: int) -> str:
    """What this item was made from: the brief, the story, and the evidence as it read then.

    A reviewer approving news-derived copy has to be able to check it against the reporting it
    claims to summarise. The snapshot is the run's own copy, so it still shows what the writer
    saw even after the story's scores and verification status have moved on.
    """
    from . import content_orchestrator as orch

    try:
        prov = orch.run_for_asset(asset_type, asset_id, org_id)
    except Exception:  # noqa: BLE001 - provenance is context; it must not take the page down
        log.exception("provenance lookup failed for %s #%s", asset_type, asset_id)
        return ""
    if prov is None:
        return ""

    brief = prov.get("editorial_brief") or {}
    ev = prov.get("evidence_snapshot") or {}
    brand_html = _brand_panel(asset_type, asset_id, org_id)
    bits = [f"<b>{esc(k.replace('_', ' ').title())}:</b> {esc(str(brief[k])[:300])}"
            for k in orch.BRIEF_FIELDS if brief.get(k)]
    story_line = ""
    if prov.get("source_type") == "crypto_news" and prov.get("source_id"):
        status = esc(str(ev.get("verification_status") or "unverified"))
        story_line = (
            f'<p>From the news story <a href="/admin/crypto-news/stories/'
            f'{int(prov["source_id"])}">{esc(str(prov.get("source_title") or "")[:120])}</a> '
            f'<span class="pill">{status}</span></p>')
    links = "".join(
        f'<li><a href="{esc(s.get("url") or "#")}" rel="noopener noreferrer" target=_blank>'
        f'{esc(s.get("publisher") or "source")}</a> '
        f'<span class=muted>{esc((s.get("published_at") or "")[:10])}</span></li>'
        for s in (ev.get("sources") or [])[:8])
    disputed = ev.get("disputed_claims") or []
    disputed_html = ("<div class=warnbox><b>Reported inconsistently:</b><ul>"
                     + "".join(f"<li>{esc(str(c)[:300])}</li>" for c in disputed[:5])
                     + "</ul></div>") if disputed else ""
    return f"""<div class=card>
<h2>What this was made from</h2>
<p class=muted>Production run <a href="/admin/pipeline/create">#{int(prov['id'])}</a> &middot;
topic: {esc(str(prov.get('topic') or '')[:160])} &middot; angle: {esc(str(prov.get('angle') or ''))}</p>
{story_line}{disputed_html}{brand_html}
{('<p class=muted style="font-size:13px">' + ' &middot; '.join(bits) + '</p>') if bits else ''}
{('<p class=muted style="font-size:13px">Reporting cited:</p><ul style="font-size:13px">' + links + '</ul>') if links else ''}
</div>"""


@router.get("/admin/review/{item_id}", response_class=HTMLResponse)
def review_page(item_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    from . import pipeline
    org_id = require_org()
    item = publishing.get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such post.")
    targets = publishing.targets_of(item_id)
    entry = media_for_items([item_id]).get(item_id)
    project = project_of_item(item_id, org_id)
    reviewer = publishing.is_reviewer(user)
    can_edit = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["editor"]

    provenance_html = _provenance_card("content_item", item_id, org_id)

    comp = item.get("compliance") or {}
    blocking = comp.get("blocking") or []
    comp_html = ("<div class=badbox><b>Blocked by compliance:</b> "
                 + ", ".join(esc(f"{b.get('rule')} ({b.get('match')})") for b in blocking)
                 + "</div>" if blocking else
                 "<div class=card><span class='pill ok'>compliance passed</span> "
                 "<span class=muted>risk disclaimer and no-return-promise rules checked</span>"
                 "</div>")

    pending = [t for t in targets if t["status"] in ("draft", "awaiting_review",
                                                     "changes_requested")]
    preparing = [t for t in targets if t["status"] == "processing"]
    decided = not pending and not preparing
    project_bits = ""
    if project:
        j = journey(project)
        project_bits = (f"<p class=muted>From video project "
                        f"<a href='/admin/video/{project['id']}'>#{project['id']}</a></p>"
                        + steps_html(j))
    video_changes = ""
    if project and reviewer:
        video_changes = f"""<details class=card><summary><b>Change the video</b>
<span class=muted>re-render with a new script or new footage</span></summary>
<form method=post action="/admin/video/{project['id']}/changes" class=stack>
<input type=hidden name=back value="/admin/review/{item_id}">
<label><input type=radio name=kind value=rerender checked> Re-render with new footage (same words)</label>
<label><input type=radio name=kind value=script> Edit the script, then re-render</label>
<textarea name=narration rows=8 placeholder="Only for 'Edit the script': the new narration">{esc(((project.get('artefacts') or {}).get('script') or {}).get('narration') or '')}</textarea>
<input name=note placeholder="What should change (kept in the history)">
<button>Make a new version</button>
<span class=muted>The current version is withdrawn; the new one comes back here for review in
a few minutes.</span></form></details>"""

    if not reviewer:
        bar = (f"<span class=muted>Your role ({esc(user['role'])}) can watch and edit text; a "
               f"manager approves.</span>")
    elif preparing and not pending:
        bar = ("<span class=pill>preparing media</span> <span class=muted>Each platform's size "
               "of the media is being made; approval opens in a minute or two.</span>")
    elif decided:
        bar = "<span class=muted>Nothing here is waiting for a decision.</span>"
    else:
        bar = f"""<form method=post action="/admin/review/{item_id}/approve" style="display:inline">
<button class=ok>Approve and post ({len(pending)})</button></form>
<details style="display:inline-block"><summary class=btn>Request changes</summary>
<form method=post action="/admin/review/{item_id}/changes" class=stack style="min-width:280px">
<input name=note required placeholder="What needs to change in the text">
<button>Send back</button></form></details>
<details style="display:inline-block"><summary class="btn bad">Reject</summary>
<form method=post action="/admin/review/{item_id}/reject" class=stack style="min-width:280px">
<input name=note placeholder="Why (optional)"><button class=bad>Reject this post</button>
</form></details>"""

    flash = ((f"<div class=flash>{esc(msg)}</div>" if msg else "")
             + (f"<div class=badbox>{esc(error)}</div>" if error else ""))
    body = f"""{CSS}{flash}
<p><a href="/admin/pipeline/review">&larr; Review inbox</a> ·
<a href="/admin/publishing/{item_id}">detailed view</a></p>
<h2 style="margin:4px 0">{esc(item['title'] or '(untitled)')}</h2>
<p class=muted>{esc(kind_label(entry))} · {len(targets)} destination(s) ·
{esc(publishing.ITEM_STATUS_LABEL.get(item['status'], item['status']))}</p>
{project_bits}
<div class=rv-grid>
  <div class=rv-media>{_players(entry, project, targets)}{video_changes}</div>
  <div>{comp_html}{provenance_html}<h3>Text per platform</h3>
  {"".join(_target_card(t, can_edit) for t in targets) or '<div class=card muted>No destinations.</div>'}
  </div>
</div>
<div class=rv-bar>{bar}</div>"""
    return HTMLResponse(pipeline._page("Review post", "review", body, user, org_id))


def _back(item_id: int, msg: str = "", error: str = "") -> RedirectResponse:
    query = f"msg={quote_plus(msg[:300])}" if msg else f"error={quote_plus(error[:300])}"
    return RedirectResponse(f"/admin/review/{item_id}?{query}", status_code=303)


@router.post("/admin/review/{item_id}/approve")
def review_approve(item_id: int, user=Depends(require_viewer)):
    require_org()
    result = publishing.approve(item_id, user, mode="bulk", note="Approved on the review page.")
    if not result["approved"] and result["refused"]:
        return _back(item_id, error=result["refused"][0]["reason"])
    blog_queued = _send_blog_articles(item_id, result.get("auto_published") or [])
    msg = f"Approved {len(result['approved'])} destination(s)."
    if blog_queued:
        msg += " The website blog collects the article on its next hourly run."
    if result["refused"]:
        msg += f" {len(result['refused'])} could not be approved: " + \
               "; ".join(r["reason"] for r in result["refused"][:2])
    return _back(item_id, msg=msg)


def _send_blog_articles(item_id: int, already: list[int]) -> int:
    """Queue the blog articles this approval just approved, as the Blog page's button does.

    For the blog, publishing only puts the article on the feed the website collects; the website
    checks, builds and tests it before a page exists. Approving here used to stop at "approved",
    so the article never reached the website.
    """
    from . import blogui  # the Blog page owns how an article is handed over
    rows = q("""SELECT * FROM social_platform_targets
                 WHERE item_id = %s AND platform = 'blog' AND status = 'approved'""", (item_id,))
    sent = 0
    for target in rows:
        if target["id"] not in already:
            blogui._publish(target, target["org_id"])
        sent += 1
    return sent


@router.post("/admin/review/{item_id}/changes")
async def review_changes(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    publishing.request_changes(item_id, user, note=str(form.get("note") or ""))
    return _back(item_id, msg="Sent back with your note. Edit the text above, then approve.")


@router.post("/admin/review/{item_id}/reject")
async def review_reject(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    result = publishing.cancel(item_id, user,
                               note=str(form.get("note") or "") or "Rejected on review.")
    return _back(item_id, msg=f"Rejected. Cancelled: {', '.join(result['cancelled']) or 'none'}.")


@router.post("/admin/review/target/{target_id}/edit")
async def review_edit_target(target_id: int, request: Request, user=Depends(require_viewer)):
    org_id = require_org()
    target = one("SELECT item_id FROM social_platform_targets WHERE id = %s AND org_id = %s",
                 (target_id, org_id))
    if target is None:
        raise HTTPException(404, "No such destination.")
    if ROLE_RANK.get(user["role"], 0) < ROLE_RANK["editor"]:
        raise HTTPException(403, "An editor edits text.")
    form = await request.form()
    try:
        publishing.edit_target(target_id, user, title=str(form.get("title") or "") or None,
                               body=str(form.get("body") or ""))
    except HTTPException as exc:
        return _back(target["item_id"], error=str(exc.detail))
    return _back(target["item_id"], msg="Text saved and re-checked.")


# =============================================================================== video changes

def withdraw_filed(project_id: int, org_id: int, user, note: str) -> list[int]:
    """Cancel what is still waiting from this project's earlier cut, and make the autopilot run
    file the next cut when it is ready. Returns the items touched."""
    items = [r["id"] for r in q(
        """SELECT DISTINCT x AS id FROM (
               SELECT item_id AS x FROM autopilot_runs WHERE video_project_id = %s
               UNION SELECT short_item_id FROM autopilot_runs WHERE video_project_id = %s
               UNION SELECT jsonb_array_elements_text(
                        coalesce(artefacts->'filed_item_ids', '[]'::jsonb))::bigint
                 FROM video_projects WHERE id = %s) s WHERE x IS NOT NULL""",
        (project_id, project_id, project_id))]
    for item_id in items:
        try:
            publishing.cancel(item_id, user, note=note[:500] or "Replaced by a new version.")
        except HTTPException:
            log.info("could not withdraw item %s", item_id)
    q("""UPDATE autopilot_runs SET status = 'rendering', item_id = NULL, short_item_id = NULL,
                detail = 'A new version of the video is being made.'
          WHERE video_project_id = %s AND org_id = %s""", (project_id, org_id))
    q("""UPDATE video_projects SET artefacts = artefacts - 'filed_item_ids'
          WHERE id = %s AND org_id = %s""", (project_id, org_id))
    return items


@router.post("/admin/video/{project_id}/changes")
async def video_changes(project_id: int, request: Request, user=Depends(require_viewer)):
    from . import video
    org_id = require_org()
    if not publishing.is_reviewer(user):
        raise HTTPException(403, "A manager asks for a new version.")
    project = one("SELECT * FROM video_projects WHERE id = %s AND org_id = %s",
                  (project_id, org_id))
    if project is None:
        raise HTTPException(404, "No such video project.")
    form = await request.form()
    kind = str(form.get("kind") or "rerender")
    note = str(form.get("note") or "").strip()
    back = str(form.get("back") or "")
    back = back if back.startswith("/admin/") else f"/admin/video/{project_id}"
    narration = str(form.get("narration") or "").strip()
    if kind == "script" and len(narration.split()) < 20:
        return RedirectResponse(f"{back}?error=" + quote_plus(
            "Write the new script in the box (at least 20 words)."), status_code=303)
    withdraw_filed(project_id, org_id, user, note or "Replaced by a new version.")
    q("""UPDATE video_projects SET artefacts = artefacts || '{"script_approved": true}'::jsonb
          WHERE id = %s""", (project_id,))
    from . import storyboard, storyboardui
    storyboard_project = storyboard.engine_of(project["artefacts"] or {}) == storyboard.ENGINE
    if kind == "script":
        if storyboard_project:
            storyboardui.hold_for_review(project_id)
        video.edit_narration(project_id, narration, actor_id=user["id"])
        what = ("the new script is being checked and split into scenes for you to review"
                if storyboard_project else "the new script is being checked, voiced and rendered")
    elif storyboard_project:
        storyboardui.open_for_edits(project_id)
        audit("video.changes", str(project_id), f"{kind}: {note[:200]}")
        return RedirectResponse(f"/admin/video/{project_id}?msg=" + quote_plus(
            "Change any scene below (what is said, the picture, the words on screen), then "
            "press Make new version. Only the scenes you change are re-made.")
            + "#storyboard", status_code=303)
    else:
        video.retry_stage(project_id, "broll", actor_id=user["id"])
        what = "new footage is being gathered and the video re-rendered"
    audit("video.changes", str(project_id), f"{kind}: {note[:200]}")
    return RedirectResponse(f"/admin/video/{project_id}?msg=" + quote_plus(
        f"New version started: {what}. It comes back for review in a few minutes."),
        status_code=303)


@router.post("/admin/video/{project_id}/reject")
async def video_reject(project_id: int, request: Request, user=Depends(require_viewer)):
    from . import video
    org_id = require_org()
    if not publishing.is_reviewer(user):
        raise HTTPException(403, "A manager rejects a video.")
    if one("SELECT 1 AS x FROM video_projects WHERE id = %s AND org_id = %s",
           (project_id, org_id)) is None:
        raise HTTPException(404, "No such video project.")
    form = await request.form()
    note = str(form.get("note") or "").strip() or "Rejected on review."
    withdraw_filed(project_id, org_id, user, note)
    q("UPDATE autopilot_runs SET status = 'skipped', detail = %s WHERE video_project_id = %s",
      (f"Rejected: {note}"[:1000], project_id))
    video.cancel_project(project_id)
    audit("video.rejected", str(project_id), note[:200])
    return RedirectResponse(f"/admin/video/{project_id}?msg=" + quote_plus(
        "Rejected. Nothing from this video will be posted."), status_code=303)


def preview_card(project: dict, user) -> str:
    """The top of a video project page once a cut exists: watch it, then decide."""
    shorts = project.get("short_asset_ids") or []
    ids = [i for i in [project.get("main_asset_id"), *shorts] if i]
    if not ids:
        return ""
    assets = q("""SELECT id, filename, mime, bytes, duration_s, width, height FROM media_assets
                   WHERE id = ANY(%s) ORDER BY id""", (ids,))
    thumb = ((project.get("artefacts") or {}).get("render") or {}).get("thumbnail") or {}
    entry = {"videos": [a for a in assets if (a["mime"] or "").startswith("video/")],
             "images": [], "poster": {"id": thumb["asset_id"]} if thumb.get("asset_id") else None}
    j = journey(project)
    reviewer = publishing.is_reviewer(user)
    narration = ((project.get("artefacts") or {}).get("script") or {}).get("narration") or ""
    decide = ""
    if reviewer and project["status"] != "cancelled":
        decide = f"""<div class=rv-bar>{j['action']}
<details style="display:inline-block"><summary class=btn>Make a new version</summary>
<form method=post action="/admin/video/{project['id']}/changes" class=stack style="min-width:320px">
<label><input type=radio name=kind value=rerender checked> New footage, same words</label>
<label><input type=radio name=kind value=script> Edit the script, then re-render</label>
<textarea name=narration rows=8>{esc(narration)}</textarea>
<input name=note placeholder="What should change"><button>Start new version</button>
</form></details>
<details style="display:inline-block"><summary class="btn bad">Reject</summary>
<form method=post action="/admin/video/{project['id']}/reject" class=stack style="min-width:260px">
<input name=note placeholder="Why (optional)"><button class=bad>Reject video</button></form>
</details></div>"""
    return f"""{CSS}<div class=card><h3>Watch the video</h3>
<div class=rv-media style="max-width:900px">{_players(entry, project, [])}</div>{decide}</div>"""
