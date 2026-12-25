"""FastAPI API endpoints (`/crypto-news/*`) and server-rendered Admin UI (`/admin/crypto-news/*`).

Authorization strictly follows repository conventions:
- Admin HTML pages (`/admin/crypto-news*`) declare ``require_role(...)``.
- Machine ingestion trigger ``POST /crypto-news/ingest`` declares ``require_key``.
- API reads declare ``require_viewer``, editorial actions declare ``require_editor``, and
  source mutations declare ``require_admin``.
- Every query takes ``org_id`` exclusively from ``orgs.require_org()``.
"""
from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import social, video
from ..auth import ROLE_RANK, audit
from ..common import require_admin, require_editor, require_key, require_viewer
from ..db import q
from ..orgs import require_org
from ..ui import admin_page, bar_chart, esc
from . import categorization, content_bridge, ingestion, jobs as cn_jobs, schemas, service, sources, verification
from .utils import UnsafeURL, safe_external_url

router = APIRouter(tags=["crypto-news"])

_UI_CATEGORIES = (
    ("Bitcoin", "Bitcoin"),
    ("Ethereum", "Ethereum"),
    ("Altcoins", "Altcoins"),
    ("DeFi", "DeFi"),
    ("Exchanges", "Exchanges"),
    ("Regulation and Policy", "Regulation"),
    ("ETFs", "ETFs"),
    ("Security and Hacks", "Security"),
    ("Macro Economics", "Macro"),
    ("AI and Crypto", "AI and Crypto"),
)

_UI_ASSETS = ("BTC", "ETH", "SOL", "BNB", "XRP", "USDT", "USDC", "DOGE", "ADA", "AVAX")

_VERIFY_PILL = {
    "verified": "ok",
    "corroborated": "ok",
    "needs_review": "warn",
    "disputed": "bad",
    "unverified": "",
    "archived": "",
}

_TREND_PILL = {
    "breaking": "bad",
    "trending": "ok",
    "hot": "warn",
    "rising": "ok",
    "developing": "warn",
    "normal": "",
}

_DIRECTION_ICON = {
    "rising": "&#8593; Rising",
    "stable": "&#8594; Stable",
    "declining": "&#8595; Declining",
}


# =============================================================================================
# JSON API — Sources
# =============================================================================================

@router.get("/crypto-news/sources")
def api_list_sources(user=Depends(require_viewer)):
    org_id = require_org()
    rows = sources.list_sources(org_id)
    out = []
    for r in rows:
        item = service.serialize_row(r)
        item["health"] = sources.source_health_status(r)
        out.append(item)
    return {"sources": out, "total": len(out)}


@router.post("/crypto-news/sources", status_code=201)
def api_create_source(body: schemas.SourceCreate, user=Depends(require_admin)):
    org_id = require_org()
    try:
        row = sources.create_source(org_id, **body.model_dump())
    except UnsafeURL as exc:
        raise HTTPException(400, str(exc)) from exc
    audit("crypto_news_source_created", f"source #{row['id']}", row["name"], user=user)
    return service.serialize_row(row)


@router.patch("/crypto-news/sources/{source_id}")
def api_update_source(source_id: int, body: schemas.SourceUpdate, user=Depends(require_admin)):
    org_id = require_org()
    try:
        row = sources.update_source(source_id, org_id, body.model_dump(exclude_unset=True))
    except UnsafeURL as exc:
        raise HTTPException(400, str(exc)) from exc
    if row is None:
        raise HTTPException(404, "Crypto news source not found.")
    audit("crypto_news_source_updated", f"source #{source_id}", "", user=user)
    return service.serialize_row(row)


@router.post("/crypto-news/sources/{source_id}/test")
def api_test_source(source_id: int, user=Depends(require_admin)):
    org_id = require_org()
    src = sources.get_source(source_id, org_id)
    if src is None:
        raise HTTPException(404, "Crypto news source not found.")
    return ingestion.test_source(src)


@router.post("/crypto-news/sources/{source_id}/ingest")
def api_ingest_single_source(source_id: int, user=Depends(require_admin)):
    org_id = require_org()
    src = sources.get_source(source_id, org_id)
    if src is None:
        raise HTTPException(404, "Crypto news source not found.")
    res = ingestion.ingest_source(src)
    audit("crypto_news_source_ingested", f"source #{source_id}",
          f"added={res.get('added', 0)} ok={res.get('ok')}", user=user)
    return res


# =============================================================================================
# JSON API — Stories, Trending, Breaking, Facets, History
# =============================================================================================

@router.get("/crypto-news/stories")
def api_list_stories(
    category: str = "",
    asset: str = "",
    verification_status: str = "",
    trend_label: str = "",
    status: str = "active",
    q: str = "",
    sort: str = "trend",
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user=Depends(require_viewer),
):
    org_id = require_org()
    rows, total = service.list_stories(
        org_id,
        category=category,
        asset=asset,
        verification_status=verification_status,
        trend_label=trend_label,
        status=status,
        search=q,
        sort=sort,
        limit=limit,
        offset=offset,
    )
    return {"stories": rows, "total": total, "limit": limit, "offset": offset}


@router.get("/crypto-news/stories/{story_id}")
def api_story_detail(story_id: int, user=Depends(require_viewer)):
    org_id = require_org()
    detail = service.story_detail(story_id, org_id)
    if detail is None:
        raise HTTPException(404, "Story not found.")
    return detail


@router.get("/crypto-news/trending")
def api_trending(
    category: str = "",
    asset: str = "",
    limit: int = Query(20, ge=1, le=100),
    user=Depends(require_viewer),
):
    org_id = require_org()
    rows, total = service.list_stories(
        org_id, category=category, asset=asset, sort="trend", limit=limit,
    )
    return {"stories": rows, "total": total}


@router.get("/crypto-news/breaking")
def api_breaking(limit: int = Query(20, ge=1, le=100), user=Depends(require_viewer)):
    org_id = require_org()
    rows, total = service.list_stories(
        org_id, breaking_only=True, sort="recent", limit=limit,
    )
    return {"stories": rows, "total": total}


@router.get("/crypto-news/categories")
def api_categories(user=Depends(require_viewer)):
    org_id = require_org()
    return {"categories": list(categorization.CATEGORIES), "counts": service.category_counts(org_id)}


@router.get("/crypto-news/assets")
def api_assets(user=Depends(require_viewer)):
    org_id = require_org()
    return {"assets": service.asset_counts(org_id)}


@router.get("/crypto-news/stories/{story_id}/history")
def api_story_history(story_id: int, limit: int = Query(48, ge=1, le=200), user=Depends(require_viewer)):
    org_id = require_org()
    story = service.story_detail(story_id, org_id)
    if story is None:
        raise HTTPException(404, "Story not found.")
    return {"story_id": story_id, "history": service.story_history(story_id, org_id, limit=limit)}


# =============================================================================================
# JSON API — Editorial Actions & Content/Video Bridges
# =============================================================================================

@router.post("/crypto-news/stories/{story_id}/verify")
def api_verify_story(story_id: int, body: schemas.StoryVerifyRequest, user=Depends(require_editor)):
    org_id = require_org()
    try:
        updated = verification.set_verification_status(
            story_id, org_id,
            status=body.status,
            user=user,
            notes=body.notes,
            evidence_urls=body.evidence_urls,
            supporting_claims=body.supporting_claims or None,
            contradictory_claims=body.contradictory_claims or None,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, "Story not found.")
    return service.serialize_row(updated)


@router.post("/crypto-news/stories/{story_id}/review")
def api_review_story(story_id: int, body: schemas.StoryReviewRequest, user=Depends(require_editor)):
    org_id = require_org()
    try:
        updated = verification.add_editorial_note(
            story_id, org_id,
            user=user,
            notes=body.editorial_notes,
            verification_status=body.verification_status,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, "Story not found.")
    return service.serialize_row(updated)


@router.post("/crypto-news/stories/{story_id}/archive")
def api_archive_story(story_id: int, body: schemas.StoryArchiveRequest | None = None, user=Depends(require_editor)):
    org_id = require_org()
    updated = verification.set_verification_status(
        story_id, org_id,
        status="archived",
        user=user,
        notes=(body.reason if body else "") or "Archived by editor.",
    )
    if updated is None:
        raise HTTPException(404, "Story not found.")
    return service.serialize_row(updated)


@router.post("/crypto-news/stories/{story_id}/create-content")
def api_create_content(story_id: int, body: schemas.CreateContentRequest, user=Depends(require_editor)):
    org_id = require_org()
    if body.async_job:
        job = content_bridge.enqueue_content_job(story_id, org_id, user["id"], body.model_dump())
        return {"ok": True, "queued": True, "job_id": job["id"], "story_id": story_id}
    try:
        return content_bridge.create_content_from_story(
            story_id, org_id, user=user,
            fmt=body.format, angle=body.angle,
            destination_ids=body.destination_ids, channels=body.channels,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/crypto-news/stories/{story_id}/create-video")
def api_create_video(story_id: int, body: schemas.CreateVideoRequest, user=Depends(require_editor)):
    org_id = require_org()
    if body.async_job:
        job = content_bridge.enqueue_video_job(story_id, org_id, user["id"], body.model_dump())
        return {"ok": True, "queued": True, "job_id": job["id"], "story_id": story_id}
    try:
        return content_bridge.create_video_from_story(
            story_id, org_id, user=user,
            pillar=body.pillar, length=body.length,
            approve_script=body.approve_script,
            voice=body.voice, theme=body.theme, ai_style=body.ai_style,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/crypto-news/ingest", dependencies=[Depends(require_key)])
def api_trigger_ingest(org_id: int = 1, force: bool = False):
    """Machine-triggered pipeline run (used by n8n workflow 17)."""
    return cn_jobs.run_pipeline_sync(org_id, force=force)


@router.get("/crypto-news/health")
def api_health(user=Depends(require_viewer)):
    org_id = require_org()
    return service.health_summary(org_id)


# =============================================================================================
# Admin HTML UI — /admin/crypto-news
# =============================================================================================

def _score_bar(label: str, value: float, color: str = "var(--accent)") -> str:
    pct = max(0.0, min(100.0, float(value or 0.0)))
    return (
        f'<div style="margin:6px 0"><div class=row style="justify-content:space-between;font-size:13px">'
        f'<span>{esc(label)}</span><b>{pct:.1f}</b></div>'
        f'<div style="height:8px;background:var(--chip);border-radius:6px;overflow:hidden">'
        f'<div style="width:{pct:.1f}%;height:100%;background:{color}"></div></div></div>'
    )


def _story_card(s: dict) -> str:
    st_id = s["id"]
    v_status = s.get("verification_status") or "unverified"
    t_label = s.get("trend_label") or "normal"
    direction = _DIRECTION_ICON.get(s.get("trend_direction") or "stable", "&#8594; Stable")
    assets = "".join(f'<span class=pill>{esc(a)}</span> ' for a in (s.get("asset_symbols") or [])[:5])
    pub = s.get("original_publisher") or "Unknown"
    seen = (s.get("latest_seen_at") or "")[:16].replace("T", " ")
    trend = float(s.get("trend_score") or 0)
    rel = float(s.get("relevance_score") or 0)
    return f"""<div class=card style="margin:10px 0">
  <div class=row style="justify-content:space-between;align-items:flex-start;gap:12px">
    <div style="flex:1;min-width:260px">
      <div style="margin-bottom:4px">
        <span class="pill {_TREND_PILL.get(t_label, '')}">{esc(t_label.upper())}</span>
        <span class="pill {_VERIFY_PILL.get(v_status, '')}">{esc(v_status.replace('_', ' '))}</span>
        <span class=pill>{esc(s.get('category') or 'Market Analysis')}</span>
        {assets}
      </div>
      <div style="font-size:16px;font-weight:650;margin:4px 0">
        <a href="/admin/crypto-news/stories/{st_id}">{esc(s.get('primary_title') or '')}</a>
      </div>
      <div class=muted style="font-size:13px">{esc((s.get('summary') or '')[:220])}</div>
      <div class=muted style="font-size:12px;margin-top:6px">
        Original: <b>{esc(pub)}</b> &middot;
        {int(s.get('independent_source_count') or 1)} independent / {int(s.get('article_count') or 1)} total article(s) &middot;
        {esc(seen)} UTC &middot; {direction}
      </div>
      {_make_buttons(st_id)}
      <div style="margin-top:6px"><a href="/admin/crypto-news/stories/{st_id}">Story detail &rarr;</a></div>
    </div>
    <div style="display:flex;gap:10px;text-align:center;flex:none">
      <div style="background:var(--chip);border-radius:10px;padding:8px 12px;min-width:78px">
        <div class=muted style="font-size:11px">TREND</div>
        <div style="font-size:20px;font-weight:750">{trend:.0f}</div>
      </div>
      <div style="background:var(--chip);border-radius:10px;padding:8px 12px;min-width:78px">
        <div class=muted style="font-size:11px">RELEVANCE</div>
        <div style="font-size:20px;font-weight:750;color:var(--ok)">{rel:.0f}</div>
      </div>
    </div>
  </div>
</div>"""


def _flash(msg: str, error: str) -> str:
    return ((f'<div class=badbox><b>{esc(error)}</b></div>' if error else "")
            + (f'<div class=flash>{esc(msg)}</div>' if msg else ""))


def _make_buttons(story_id: int, *, big: bool = False) -> str:
    """One click from a story to a video, a carousel or posts, all through Content Studio.

    Each button starts a production run for this story with its evidence, creative brief and
    mandatory VyomQuant advertisement; the configurable path is one link further.
    """
    cls = "btn big" if big else "btn"
    sid = int(story_id)
    return (
        f'<div class=row style="gap:8px;flex-wrap:wrap;margin-top:8px">'
        f'<form method=post action="/admin/crypto-news/stories/{sid}/create-video" '
        f'style="display:inline"><input type=hidden name=length value=short>'
        f'<button class="{cls}">&#9654; Make video</button></form>'
        f'<form method=post action="/admin/crypto-news/stories/{sid}/create-content" '
        f'style="display:inline"><input type=hidden name=format value=carousel>'
        f'<button class="{cls}">&#9638; Make carousel</button></form>'
        f'<form method=post action="/admin/crypto-news/stories/{sid}/create-content" '
        f'style="display:inline"><input type=hidden name=format value=text>'
        f'<button class="{cls} ghost">Make posts</button></form>'
        f'<a class="{cls} ghost" href="/admin/pipeline/blog?story={sid}#news">Write an article</a>'
        f'<a class="btn ghost" href="/admin/pipeline/create?source_type=crypto_news'
        f'&amp;source_id={sid}">Customise in Content Studio</a></div>')


@router.get("/admin/crypto-news", response_class=HTMLResponse)
def crypto_news_dashboard(
    category: str = "",
    asset: str = "",
    verification_status: str = "",
    sort: str = "trend",
    q: str = "",
    page: int = Query(1, ge=1),
    msg: str = "",
    error: str = "",
    user=Depends(require_viewer),
):
    org_id = require_org()
    is_admin = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["admin"]
    stats = service.dashboard_stats(org_id)
    breaking, _ = service.list_stories(org_id, breaking_only=True, sort="recent", limit=5)
    limit = 20
    offset = (page - 1) * limit
    stories, total = service.list_stories(
        org_id,
        category=category,
        asset=asset,
        verification_status=verification_status,
        search=q,
        sort=sort,
        limit=limit,
        offset=offset,
    )
    asset_facets = [r["asset"] for r in service.asset_counts(org_id)]
    assets_to_show = list(dict.fromkeys([*_UI_ASSETS, *asset_facets]))[:12]

    last_upd = str(stats.get("last_success_at") or "Never")[:16].replace("T", " ")
    kpis = f"""<div class=grid>
  <div class="card kpi"><div class=l>Total stories</div><div class=v>{stats.get('total_stories', 0)}</div></div>
  <div class="card kpi"><div class=l>Breaking</div><div class=v style="color:var(--bad)">{stats.get('breaking_stories', 0)}</div></div>
  <div class="card kpi"><div class=l>Trending / Hot</div><div class=v style="color:var(--ok)">{stats.get('trending_stories', 0)}</div></div>
  <div class="card kpi"><div class=l>Rising</div><div class=v>{stats.get('rising_stories', 0)}</div></div>
  <div class="card kpi"><div class=l>Needs review</div><div class=v style="color:var(--warn)">{stats.get('needs_review', 0)}</div></div>
  <div class="card kpi"><div class=l>Active sources</div><div class=v>{stats.get('active_sources', 0)}</div>
    <div class=s>{stats.get('healthy_sources', 0)} healthy &middot; {stats.get('error_sources', 0)} errors</div></div>
  <div class="card kpi"><div class=l>Last update</div><div class=v style="font-size:15px;margin-top:8px">{esc(last_upd)}</div>
    <div class=s>{stats.get('articles_24h', 0)} articles / 24h</div></div>
</div>"""

    cat_chips = '<a class="chip" href="/admin/crypto-news">All</a>' + "".join(
        f'<a class="chip" href="/admin/crypto-news?category={quote_plus(val)}'
        f'{("&asset=" + quote_plus(asset)) if asset else ""}"'
        f'{" style=\"background:var(--accent);color:#fff\"" if category == val else ""}>'
        f'{esc(lbl)}</a>'
        for val, lbl in _UI_CATEGORIES
    )
    asset_chips = '<a class="chip" href="/admin/crypto-news' + (f'?category={quote_plus(category)}' if category else '') + '">All assets</a>' + "".join(
        f'<a class="chip" href="/admin/crypto-news?asset={quote_plus(a)}'
        f'{("&category=" + quote_plus(category)) if category else ""}"'
        f'{" style=\"background:var(--accent);color:#fff\"" if asset.upper() == a else ""}>'
        f'{esc(a)}</a>'
        for a in assets_to_show
    )

    breaking_html = ""
    if breaking and not category and not asset and not q:
        breaking_html = (
            '<h2>Breaking News</h2>'
            + "".join(_story_card(s) for s in breaking)
        )

    ingest_btn = (
        '<form method=post action="/admin/crypto-news/ingest" style="display:inline">'
        '<button class=btn>Ingest &amp; Refresh Now</button></form>'
        if is_admin else ""
    )

    stories_html = "".join(_story_card(s) for s in stories) or (
        '<div class=empty>No crypto news stories match the current filters yet. '
        'Add or enable feeds in <a href="/admin/crypto-news/sources">Sources</a> and run ingestion.</div>'
    )

    total_pages = max(1, (total + limit - 1) // limit)
    pager = ""
    if total_pages > 1:
        links = []
        base = f"/admin/crypto-news?category={quote_plus(category)}&asset={quote_plus(asset)}&verification_status={quote_plus(verification_status)}&sort={quote_plus(sort)}&q={quote_plus(q)}"
        if page > 1:
            links.append(f'<a class="btn ghost" href="{base}&page={page - 1}">&larr; Prev</a>')
        links.append(f'<span class=muted>Page {page} of {total_pages} ({total} stories)</span>')
        if page < total_pages:
            links.append(f'<a class="btn ghost" href="{base}&page={page + 1}">Next &rarr;</a>')
        pager = f'<div class=row style="margin-top:16px;justify-content:center">{"".join(links)}</div>'

    sort_opts = "".join(
        f'<option value="{v}" {"selected" if sort == v else ""}>{lbl}</option>'
        for v, lbl in (("trend", "Trend Score"), ("relevance", "VyomQuant Relevance"),
                       ("recent", "Most Recent"), ("importance", "Importance"))
    )
    ver_opts = "".join(
        f'<option value="{v}" {"selected" if verification_status == v else ""}>{lbl}</option>'
        for v, lbl in (("", "All statuses"), ("unverified", "Unverified"),
                       ("needs_review", "Needs review"), ("corroborated", "Corroborated"),
                       ("disputed", "Disputed"), ("verified", "Verified"))
    )

    body = f"""<div class=row style="justify-content:space-between;align-items:center">
  <h1>Crypto News Intelligence</h1>
  <div class=row>
    <a class="btn ghost" href="/admin/crypto-news/sources">Sources &amp; Health</a>
    {ingest_btn}
  </div>
</div>
{_flash(msg, error)}
{kpis}
<div class=card>
  <form method=get action="/admin/crypto-news" class=row>
    <input name=q value="{esc(q)}" placeholder="Search headlines or summaries..." style="flex:1;min-width:200px">
    <select name=sort style="width:auto">{sort_opts}</select>
    <select name=verification_status style="width:auto">{ver_opts}</select>
    <input type=hidden name=category value="{esc(category)}">
    <input type=hidden name=asset value="{esc(asset)}">
    <button class="btn ghost">Apply</button>
  </form>
  <div style="margin-top:10px"><span class=muted>Categories:</span> {cat_chips}</div>
  <div style="margin-top:6px"><span class=muted>Assets:</span> {asset_chips}</div>
</div>
{breaking_html}
<h2>Trending Now ({total})</h2>
{stories_html}
{pager}"""
    return admin_page("Crypto News", body, "crypto_news")


def _story_runs(story_id: int, org_id: int) -> str:
    """What this story has already produced, read through its Content Studio runs.

    Replaces the old `content_item_ids` array, which was declared for `social_content_items` ids,
    was being appended with `autopilot_plans` ids, and had no reader at all.
    """
    runs = q("""SELECT r.id, r.status, r.requested_outputs, r.completed_outputs,
                       r.failed_outputs, r.created_at
                  FROM content_runs r
                 WHERE r.org_id = %s AND r.source_type = 'crypto_news' AND r.source_id = %s
                 ORDER BY r.created_at DESC LIMIT 5""", (org_id, story_id))
    if not runs:
        return ('<div class=muted style="font-size:12px;margin-top:10px">'
                'No content has been produced from this story yet.</div>')
    rows = "".join(
        f'<tr><td><a href="/admin/pipeline/create">Run #{int(r["id"])}</a></td>'
        f'<td><span class=pill>{esc(str(r["status"]))}</span></td>'
        f'<td class=muted>{int(r["completed_outputs"] or 0)} of '
        f'{int(r["requested_outputs"] or 0)} done'
        + (f', {int(r["failed_outputs"])} failed' if r["failed_outputs"] else '')
        + f'</td><td class=muted>{r["created_at"]:%m-%d %H:%M}</td></tr>' for r in runs)
    return (f'<table style="margin-top:12px"><tr><th>Production run</th><th>Status</th>'
            f'<th>Outputs</th><th>When</th></tr>{rows}</table>')


@router.get("/admin/crypto-news/stories/{story_id}", response_class=HTMLResponse)
def crypto_news_story_page(
    story_id: int,
    msg: str = "",
    error: str = "",
    user=Depends(require_viewer),
):
    org_id = require_org()
    is_editor = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["editor"]
    s = service.story_detail(story_id, org_id)
    if s is None:
        raise HTTPException(404, "Story not found.")

    v_status = s.get("verification_status") or "unverified"
    t_label = s.get("trend_label") or "normal"
    t_comp = s.get("trend_components") or {}
    r_comp = s.get("relevance_components") or {}
    history = s.get("history") or []
    sources_list = s.get("sources") or []

    prov_rows = ""
    for a in sources_list:
        safe_url = safe_external_url(a.get("canonical_url"))
        link = f'<a href="{esc(safe_url)}" target="_blank" rel="noopener noreferrer">{esc(a.get("title") or safe_url)}</a>' if safe_url else esc(a.get("title") or "")
        pub_at = (a.get("published_at") or a.get("discovered_at") or "")[:16].replace("T", " ")
        prov_rows += (
            f"<tr><td><span class=pill>{esc(a.get('publisher_relationship') or 'independent')}</span></td>"
            f"<td><b>{esc(a.get('publisher') or a.get('source_name') or '')}</b>"
            f"{' <span class=\"pill ok\">primary</span>' if a.get('is_primary_source') else ''}</td>"
            f"<td>{link}<div class=muted style='font-size:12px'>{esc((a.get('description') or '')[:160])}</div></td>"
            f"<td class=muted>{esc(pub_at)}</td>"
            f"<td class=muted>{float(a.get('reliability_weight') or 0):.2f}</td></tr>"
        )

    evidence_links = "".join(
        f'<li><a href="{esc(safe_external_url(u))}" target="_blank" rel="noopener noreferrer">{esc(u)}</a></li>'
        for u in (s.get("evidence_urls") or []) if safe_external_url(u)
    ) or '<li class=muted>No evidence URLs recorded yet.</li>'

    trend_chart = (
        bar_chart(
            [(h.get("captured_at") or "")[5:16].replace("T", " ") for h in history],
            [float(h.get("trend_score") or 0) for h in history],
            height=150,
            every=max(1, len(history) // 6),
        )
        if history else '<div class=muted>No historical snapshots captured yet.</div>'
    )

    trend_bars = "".join(
        _score_bar(lbl, t_comp.get(key) or 0)
        for key, lbl in (("recency", "Recency"), ("velocity", "Coverage Velocity"),
                         ("sources", "Independent Sources"), ("importance", "Story Importance"),
                         ("reliability", "Publisher Reliability"))
    )
    if t_comp.get("engagement") is not None:
        trend_bars += _score_bar("Engagement", t_comp["engagement"])
    else:
        trend_bars += '<div class=muted style="font-size:12px;margin-top:4px">Engagement unavailable — weights dynamically renormalized.</div>'

    rel_bars = "".join(
        _score_bar(lbl, r_comp.get(key) or 0, "var(--ok)")
        for key, lbl in (("trading", "Trading Relevance"), ("market_impact", "Market Impact"),
                         ("audience", "Audience Relevance"), ("product", "VyomQuant Product Relevance"),
                         ("educational", "Educational Value"), ("importance", "Story Importance"))
    )

    # Why the story may or may not be allowed into production, stated on the page rather than
    # discovered by pressing a button and reading an error.
    try:
        content_bridge.check_creation_gate(s, target="content")
        gate_note = ("This story may be used for content. A video additionally needs it "
                     "corroborated, verified, or marked for review.")
    except ValueError as exc:
        gate_note = str(exc)

    runs_html = _story_runs(story_id, org_id)

    actions_html = ""
    if is_editor:
        actions_html = f"""<div class=two>
  <div class=card>
    <h2>Editorial &amp; Verification</h2>
    <form method=post action="/admin/crypto-news/stories/{story_id}/verify">
      <label>Verification status</label>
      <select name=status>
        {"".join(f'<option value="{st}" {"selected" if v_status == st else ""}>{st.replace("_", " ").title()}</option>'
                 for st in ("needs_review", "corroborated", "verified", "disputed", "unverified", "archived"))}
      </select>
      <label style="display:block;margin-top:8px">Verification / editorial notes</label>
      <textarea name=notes rows=3 placeholder="Cite primary sources or reason for status change...">{esc(s.get('verification_notes') or '')}</textarea>
      <label style="display:block;margin-top:8px">Primary evidence URL (optional)</label>
      <input name=evidence_url placeholder="https://sec.gov/...">
      <div class=row style="margin-top:10px">
        <button class="btn ok">Save Verification</button>
      </div>
    </form>
    <div class=row style="margin-top:10px">
      <form method=post action="/admin/crypto-news/stories/{story_id}/review">
        <input type=hidden name=editorial_notes value="Flagged for editorial review">
        <button class="btn ghost">Mark for Review</button>
      </form>
      <form method=post action="/admin/crypto-news/stories/{story_id}/archive">
        <button class="btn ghost">Archive</button>
      </form>
    </div>
  </div>
  <div class=card>
    <h2>Make content from this story</h2>
    <p>Every output opens on the news, explains it with its sources, then carries a
    VyomQuant advertisement and call to action. Nothing is posted until you approve it.</p>
    {_make_buttons(story_id, big=True)}
    <div class=muted style="font-size:12px">{esc(gate_note)}</div>
    {runs_html}
  </div>
</div>"""

    linked_videos = "".join(
        f'<a class="chip" href="/admin/video/{vid}">Video project #{vid}</a>'
        for vid in (s.get("video_project_ids") or [])
    )

    body = f"""<div class=row style="justify-content:space-between">
  <a href="/admin/crypto-news">&larr; Back to Crypto News</a>
  <div>{linked_videos}</div>
</div>
{_flash(msg, error)}
<div class=card>
  <div style="margin-bottom:6px">
    <span class="pill {_TREND_PILL.get(t_label, '')}">{esc(t_label.upper())}</span>
    <span class="pill {_VERIFY_PILL.get(v_status, '')}">{esc(v_status.replace('_', ' '))}</span>
    <span class=pill>{esc(s.get('category') or '')}</span>
    <span class=pill>{esc(s.get('sentiment') or 'neutral')} ({float(s.get('sentiment_confidence') or 0.5):.2f})</span>
    {"".join(f'<span class=pill>{esc(a)}</span> ' for a in (s.get('asset_symbols') or []))}
  </div>
  <h1>{esc(s.get('primary_title') or '')}</h1>
  <p>{esc(s.get('summary') or '')}</p>
  <div class=muted>
    Categories: {esc(', '.join(s.get('categories') or []))} &middot;
    Keywords: {esc(', '.join(s.get('keywords') or []))} &middot;
    Entities: {esc(', '.join(s.get('entities') or []))} &middot;
    Event type: {esc(s.get('event_type') or 'news')}
  </div>
  {f'<div class=warnbox><b>Verification note:</b> {esc(s["verification_notes"])}</div>' if s.get('verification_notes') else ''}
  {f'<div class=flash><b>Editorial note:</b> {esc(s["editorial_notes"])}</div>' if s.get('editorial_notes') else ''}
</div>
<div class=two>
  <div class=card>
    <h2>Trend Score: {float(s.get('trend_score') or 0):.1f} / 100</h2>
    {trend_bars}
  </div>
  <div class=card>
    <h2>VyomQuant Relevance: {float(s.get('relevance_score') or 0):.1f} / 100</h2>
    {rel_bars}
  </div>
</div>
<div class=card>
  <h2>Trend History</h2>
  {trend_chart}
</div>
<div class=card>
  <h2>Source Provenance ({len(sources_list)} article(s), {int(s.get('independent_source_count') or 1)} independent)</h2>
  <table><tr><th>Relation</th><th>Publisher</th><th>Headline &amp; Excerpt</th><th>Published</th><th>Reliability</th></tr>
  {prov_rows or '<tr><td colspan=5 class=muted>No linked articles.</td></tr>'}</table>
</div>
<div class=card>
  <h2>Evidence Links</h2>
  <ul>{evidence_links}</ul>
</div>
{actions_html}"""
    return admin_page(s.get("primary_title") or "Story Details", body, "crypto_news")


@router.get("/admin/crypto-news/sources", response_class=HTMLResponse)
def crypto_news_sources_page(msg: str = "", error: str = "", user=Depends(require_viewer)):
    org_id = require_org()
    is_admin = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["admin"]
    srcs = sources.list_sources(org_id)
    rows = ""
    for s in srcs:
        health = sources.source_health_status(s)
        hpill = {"healthy": "ok", "degraded": "warn", "error": "bad", "disabled": "", "pending": "warn"}.get(health, "")
        last_f = str(s["last_fetched_at"])[:16].replace("T", " ") if s.get("last_fetched_at") else "Never"
        actions = ""
        if is_admin:
            actions = (
                f'<form method=post action="/admin/crypto-news/sources/{s["id"]}/toggle" style="display:inline">'
                f'<button class="btn ghost" style="padding:4px 8px">{"Disable" if s["enabled"] else "Enable"}</button></form> '
                f'<form method=post action="/admin/crypto-news/sources/{s["id"]}/test" style="display:inline">'
                f'<button class="btn ghost" style="padding:4px 8px">Test</button></form> '
                f'<form method=post action="/admin/crypto-news/sources/{s["id"]}/ingest" style="display:inline">'
                f'<button class="btn ghost" style="padding:4px 8px">Ingest</button></form>'
            )
        rows += (
            f"<tr><td><b>{esc(s['name'])}</b><div class=muted style='font-size:12px'>{esc(s['publisher'])} &middot; T{s['tier']} &middot; {esc(s['category'])}</div></td>"
            f"<td class=muted style='max-width:260px;overflow-wrap:anywhere'>{esc(s['feed_url'])}</td>"
            f"<td><span class=\"pill {hpill}\">{esc(health)}</span></td>"
            f"<td class=muted>{float(s['reliability_weight']):.2f}</td>"
            f"<td class=muted>{int(s['total_articles'] or 0)}</td>"
            f"<td class=muted>{esc(last_f)}<div style='font-size:11px'>HTTP {esc(s.get('last_http_status') or '-')} &middot; fails {int(s.get('failed_fetches') or 0)}</div></td>"
            f"<td class=muted style='max-width:220px;overflow-wrap:anywhere'>{esc(s.get('last_error') or '')}</td>"
            f"<td>{actions}</td></tr>"
        )

    add_form = ""
    if is_admin:
        add_form = """<div class=card>
  <h2>Add New Source</h2>
  <form method=post action="/admin/crypto-news/sources/new">
    <div class=row>
      <div style="flex:1;min-width:180px"><label>Name</label><input name=name required placeholder="Example Crypto News"></div>
      <div style="flex:2;min-width:240px"><label>Feed URL (HTTP/HTTPS)</label><input name=feed_url required placeholder="https://example.com/rss"></div>
      <div><label>Type</label><select name=feed_type style="width:auto"><option value=rss>RSS</option><option value=atom>Atom</option><option value=json>JSON Feed</option></select></div>
    </div>
    <div class=row style="margin-top:8px">
      <div style="flex:1"><label>Publisher</label><input name=publisher placeholder="Publisher name"></div>
      <div style="flex:1"><label>Category</label><input name=category value="general"></div>
      <div><label>Tier</label><select name=tier style="width:auto"><option value=1>Tier 1</option><option value=2 selected>Tier 2</option><option value=3>Tier 3</option></select></div>
      <div><label>Reliability (0-1)</label><input name=reliability_weight type=number step=0.05 min=0 max=1 value=0.75 style="width:90px"></div>
      <div><label>Interval (sec)</label><input name=fetch_interval_seconds type=number min=60 max=86400 value=600 style="width:100px"></div>
      <div style="align-self:flex-end"><button class=btn>Add Source</button></div>
    </div>
  </form>
</div>"""

    body = f"""<div class=row style="justify-content:space-between;align-items:center">
  <h1>Crypto News Sources ({len(srcs)})</h1>
  <div class=row>
    <a class="btn ghost" href="/admin/crypto-news">&larr; Dashboard</a>
    {('<form method=post action="/admin/crypto-news/ingest" style="display:inline"><button class=btn>Ingest All</button></form>' if is_admin else '')}
  </div>
</div>
{_flash(msg, error)}
{add_form}
<div class=card style="overflow-x:auto">
  <table><tr><th>Source</th><th>Feed URL</th><th>Health</th><th>Weight</th><th>Articles</th><th>Last fetch</th><th>Last error</th><th></th></tr>
  {rows or '<tr><td colspan=8 class=muted>No sources configured yet.</td></tr>'}</table>
</div>"""
    return admin_page("Crypto News Sources", body, "crypto_news")


# =============================================================================================
# Admin UI Form Handlers (POST)
# =============================================================================================

@router.post("/admin/crypto-news/ingest")
def ui_ingest_all(user=Depends(require_admin)):
    org_id = require_org()
    res = cn_jobs.run_pipeline_sync(org_id, force=True)
    ing = res["ingestion"]
    msg = (f"Ingested {ing['sources_checked']} source(s): {ing['added']} new article(s), "
           f"{ing['failed']} error(s). Clustered {res['clustering']['processed']}, "
           f"scored {res['scoring']['scored']}.")
    audit("crypto_news_manual_ingest", f"org #{org_id}", msg, user=user)
    return RedirectResponse(f"/admin/crypto-news?msg={quote_plus(msg)}", status_code=303)


@router.post("/admin/crypto-news/sources/new")
def ui_add_source(
    name: str = Form(...),
    feed_url: str = Form(...),
    feed_type: str = Form("rss"),
    publisher: str = Form(""),
    category: str = Form("general"),
    tier: int = Form(2),
    reliability_weight: float = Form(0.75),
    fetch_interval_seconds: int = Form(600),
    user=Depends(require_admin),
):
    org_id = require_org()
    try:
        row = sources.create_source(
            org_id,
            name=name,
            feed_url=feed_url,
            feed_type=feed_type if feed_type in ("rss", "atom", "json") else "rss",
            publisher=publisher,
            category=category,
            tier=max(1, min(3, tier)),
            reliability_weight=max(0.0, min(1.0, reliability_weight)),
            fetch_interval_seconds=max(60, min(86400, fetch_interval_seconds)),
        )
    except UnsafeURL as exc:
        return RedirectResponse(f"/admin/crypto-news/sources?error={quote_plus(str(exc))}", status_code=303)
    audit("crypto_news_source_created", f"source #{row['id']}", row["name"], user=user)
    return RedirectResponse(f"/admin/crypto-news/sources?msg={quote_plus('Source added.')}", status_code=303)


@router.post("/admin/crypto-news/sources/{source_id}/toggle")
def ui_toggle_source(source_id: int, user=Depends(require_admin)):
    org_id = require_org()
    src = sources.get_source(source_id, org_id)
    if src is None:
        raise HTTPException(404, "Source not found.")
    sources.update_source(source_id, org_id, {"enabled": not bool(src["enabled"])})
    audit("crypto_news_source_toggled", f"source #{source_id}", f"enabled={not bool(src['enabled'])}", user=user)
    return RedirectResponse("/admin/crypto-news/sources?msg=Source+updated.", status_code=303)


@router.post("/admin/crypto-news/sources/{source_id}/test")
def ui_test_source(source_id: int, user=Depends(require_admin)):
    org_id = require_org()
    src = sources.get_source(source_id, org_id)
    if src is None:
        raise HTTPException(404, "Source not found.")
    res = ingestion.test_source(src)
    if res.get("ok"):
        msg = f"{src['name']} OK (HTTP {res.get('status')}, {res.get('entries_found')} sample entries)."
        return RedirectResponse(f"/admin/crypto-news/sources?msg={quote_plus(msg)}", status_code=303)
    return RedirectResponse(
        f"/admin/crypto-news/sources?error={quote_plus(res.get('error') or 'Feed test failed.')}",
        status_code=303,
    )


@router.post("/admin/crypto-news/sources/{source_id}/ingest")
def ui_ingest_single(source_id: int, user=Depends(require_admin)):
    org_id = require_org()
    src = sources.get_source(source_id, org_id)
    if src is None:
        raise HTTPException(404, "Source not found.")
    res = ingestion.ingest_source(src)
    if res.get("ok"):
        msg = f"Ingested {src['name']}: {res.get('added', 0)} new, {res.get('skipped', 0)} skipped."
        return RedirectResponse(f"/admin/crypto-news/sources?msg={quote_plus(msg)}", status_code=303)
    return RedirectResponse(
        f"/admin/crypto-news/sources?error={quote_plus(res.get('error') or 'Ingestion failed.')}",
        status_code=303,
    )


@router.post("/admin/crypto-news/stories/{story_id}/verify")
def ui_verify_story(
    story_id: int,
    status: str = Form("verified"),
    notes: str = Form(""),
    evidence_url: str = Form(""),
    user=Depends(require_editor),
):
    org_id = require_org()
    urls = [evidence_url.strip()] if evidence_url.strip() else []
    try:
        updated = verification.set_verification_status(
            story_id, org_id, status=status, user=user, notes=notes, evidence_urls=urls
        )
    except ValueError as exc:
        return RedirectResponse(
            f"/admin/crypto-news/stories/{story_id}?error={quote_plus(str(exc))}", status_code=303
        )
    if updated is None:
        raise HTTPException(404, "Story not found.")
    return RedirectResponse(
        f"/admin/crypto-news/stories/{story_id}?msg={quote_plus(f'Status updated to {status}.')}",
        status_code=303,
    )


@router.post("/admin/crypto-news/stories/{story_id}/review")
def ui_review_story(story_id: int, editorial_notes: str = Form(""), user=Depends(require_editor)):
    org_id = require_org()
    updated = verification.add_editorial_note(
        story_id, org_id, user=user, notes=editorial_notes or "Marked for review."
    )
    if updated is None:
        raise HTTPException(404, "Story not found.")
    return RedirectResponse(
        f"/admin/crypto-news/stories/{story_id}?msg=Marked+for+review.", status_code=303
    )


@router.post("/admin/crypto-news/stories/{story_id}/archive")
def ui_archive_story(story_id: int, user=Depends(require_editor)):
    org_id = require_org()
    updated = verification.set_verification_status(
        story_id, org_id, status="archived", user=user, notes="Archived from admin UI."
    )
    if updated is None:
        raise HTTPException(404, "Story not found.")
    return RedirectResponse("/admin/crypto-news?msg=Story+archived.", status_code=303)


@router.post("/admin/crypto-news/stories/{story_id}/create-content")
async def ui_create_content(story_id: int, request: Request, user=Depends(require_editor)):
    org_id = require_org()
    form = await request.form()
    fmt = str(form.get("format") or "text")
    if fmt not in ("text", "carousel", "article"):
        fmt = "text"
    dest_ids = [int(v) for v in form.getlist("destination_ids") if str(v).isdigit()]
    try:
        res = content_bridge.create_content_from_story(
            story_id, org_id, user=user, fmt=fmt, destination_ids=dest_ids
        )
    except Exception as exc:  # noqa: BLE001
        return RedirectResponse(
            f"/admin/crypto-news/stories/{story_id}?error={quote_plus(str(exc))}", status_code=303
        )
    if fmt == "carousel":
        msg = (f"Carousel started (run #{res['run_id']}): the slides render on the worker in a "
               f"couple of minutes and appear under Production runs below.")
    elif res.get("mode") == "autopilot_plan":
        msg = f"Content job queued (plan #{res['plan_id']}). Output lands in Review inbox."
    else:
        msg = (f"Run #{res['run_id']}: {len(res.get('drafts') or [])} compliance-checked "
               f"draft(s) are waiting in Review.")
    # The run panel in Content Studio shows every output of the run, its brand check and, for a
    # carousel, the slides themselves.
    return RedirectResponse(
        f"/admin/pipeline/create?fmt={quote_plus(fmt)}&source_type=crypto_news"
        f"&source_id={int(story_id)}&msg={quote_plus(msg)}#runs", status_code=303)


@router.post("/admin/crypto-news/stories/{story_id}/create-video")
def ui_create_video(
    story_id: int,
    pillar: str = Form("educational"),
    length: str = Form("short"),
    approve_script: str = Form(""),
    user=Depends(require_editor),
):
    if length not in ("short", "standard", "long"):
        length = "short"
    org_id = require_org()
    try:
        res = content_bridge.create_video_from_story(
            story_id, org_id, user=user, pillar=pillar, length=length,
            approve_script=bool(approve_script),
        )
    except Exception as exc:  # noqa: BLE001
        return RedirectResponse(
            f"/admin/crypto-news/stories/{story_id}?error={quote_plus(str(exc))}", status_code=303
        )
    return RedirectResponse(
        f"/admin/video/{res['video_project_id']}", status_code=303
    )
