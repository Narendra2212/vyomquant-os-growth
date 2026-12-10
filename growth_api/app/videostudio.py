"""The operator surface for the FFmpeg video pipeline: `/admin/video`.

WHY THIS MODULE EXISTS AT ALL, AND WHY IT IS SEPARATE FROM `video.py`.

`video.py` is the pipeline: seven stages, their job handlers, the artefact contract and the
operator actions (`create_project`, `retry_stage`, `edit_narration`, `cancel_project`). Every one
of those was reachable from Python and none of them was reachable from the product. The module
declared no `APIRouter`, `main.py` never included one, and `create_project` had no callers --
so the only way to start a video project in a running deployment was to connect to Postgres and
`INSERT INTO video_projects` by hand.

That was not a cosmetic gap. `video_projects` rows are what this application calls a *campaign*,
and three other surfaces already depend on them existing:

  * `creative._campaign_options` builds the campaign dropdown on the Vizard and Adobe forms by
    selecting from `video_projects`. With no row-creating path the dropdown was always empty, so
    no recording, clip or design could be attributed to a campaign.
  * `creative.ready_clips_for_project` feeds approved clips to the render stage as b-roll. It
    takes a project id, so with no projects it was unreachable code.
  * `veostudio` writes generated scenes into `video_projects.artefacts -> broll -> clips`, and
    its own project picker reads the same table.

So the whole composition half of the product was dead behind one missing router. This module is
that router.

IT IS A SEPARATE FILE RATHER THAN A SECTION OF `video.py` for the reason `veo.py` and
`veostudio.py` are already separate: the adapter and the pipeline are imported by the worker,
which has no web framework concerns, while the pages are imported by the API. Following the
convention that already exists costs nothing and means a reader who knows one pair knows this
one. `video.py` keeps the state machine and stays free of HTML; this file renders and never
decides.

WHAT IT DELIBERATELY DOES NOT DO.

No stage logic lives here. Every action is a call into `video.*`, so the rules about what may be
retried, what an edit re-checks and what cancelling cancels are stated once in the pipeline and
cannot drift. In particular `edit_narration` deliberately routes the new text back through the
compliance stage rather than marking the project compliant, and this page does not offer a way
around that.

ROLES. Reading the pipeline is `viewer`: a stuck project nobody can see is a project nobody
unblocks, and the page shows no credential. Everything that spends money or worker time is
`editor` on its own path, because this application's convention -- asserted by
`test_prop_route_roles` -- is that one path declares exactly one minimum role.

THE WORKER WARNING IS COMPUTED FROM DATA, NOT FROM CONFIGURATION. `video_voiceover`,
`video_broll` and `video_render` are in `jobs.HEAVY_KINDS`, which means on a deployment that sets
`JOB_EXCLUDE_KINDS=heavy` the API will not run them and a worker container must. Rather than
reporting what the environment variable says, the overview measures the oldest queued heavy job
for this org: configuration can claim a worker exists, a job that has been queued for an hour
proves one does not.
"""

from __future__ import annotations

import json
import logging
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import jobs, looks, video
from .auth import audit, current_user
from .common import require_editor, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter()

#: Pill classes per project status, matching the vocabulary the rest of the admin area uses so a
#: `blocked` project looks the same here as a `blocked` clip project does under `/admin/creative`.
STATUS_PILL = {
    "queued": "", "running": "warn", "blocked": "bad", "failed": "bad",
    "awaiting_review": "warn", "awaiting_script": "warn", "ready": "ok", "cancelled": "",
}

#: What each status means for the person reading it, in terms of who acts next. Written out
#: because `blocked` and `failed` look equally alarming and need opposite responses: a failed
#: stage is retried automatically, a blocked one is waiting for a human edit.
STATUS_HELP = {
    "queued": "Waiting for a worker to pick up the next stage. Nothing to do.",
    "running": "A stage is executing now.",
    "blocked": "Stopped for a reason a retry will not fix: a compliance finding, a missing "
               "binary or an absent credential. Read the error, then edit or re-run.",
    "failed": "A stage raised an unexpected error. The job retries with backoff on its own.",
    "awaiting_script": "The script is written and passed compliance. Read it, edit it if you "
                       "like, and approve it: the voiceover, footage and render then run "
                       "straight away.",
    "awaiting_review": "Every stage finished. A person reviews the cut and the SEO package.",
    "ready": "Reviewed and done.",
    "cancelled": "Stopped by an operator. Artefacts and events are kept.",
}

#: The heavy stages, named here so the overview can explain *which* work needs a worker rather
#: than warning vaguely that something is stuck. Derived from `jobs.HEAVY_KINDS` rather than
#: retyped, so adding a heavy video stage cannot leave this list behind.
HEAVY_VIDEO_KINDS = tuple(k for k in jobs.HEAVY_KINDS if k.startswith("video_"))

#: How long a heavy job may sit queued before the page calls it a worker problem. Ten minutes is
#: longer than any tick interval and shorter than an operator's patience.
STALLED_AFTER_SECONDS = 600


# ---------------- reads ----------------

def list_projects(org_id: int, limit: int = 50) -> list[dict]:
    """Projects newest first, with the counts the overview needs joined in.

    The event and asset counts come from the same statement rather than from a query per row:
    the list is the page's hot path and a per-row count is how a listing becomes slow once a
    deployment has a few hundred projects.
    """
    return q("""SELECT p.*,
                       u.name AS created_by_name,
                       a.filename AS main_filename,
                       a.duration_s AS main_duration_s,
                       coalesce(array_length(p.short_asset_ids, 1), 0) AS shorts,
                       (SELECT count(*) FROM video_project_events e
                         WHERE e.project_id = p.id) AS events
                  FROM video_projects p
                  LEFT JOIN users u ON u.id = p.created_by
                  LEFT JOIN media_assets a ON a.id = p.main_asset_id
                 WHERE p.org_id = %s
                 ORDER BY p.created_at DESC
                 LIMIT %s""", (org_id, limit))


def get_project(project_id: int, org_id: int) -> dict | None:
    """One project, scoped to the org.

    The org predicate is in the statement rather than checked after loading, so a mistyped id
    belonging to another tenant is indistinguishable from an id that does not exist. Returning
    404 for both is the point: a different status code would confirm the row is there.
    """
    return one("""SELECT p.*, u.name AS created_by_name
                    FROM video_projects p
                    LEFT JOIN users u ON u.id = p.created_by
                   WHERE p.id = %s AND p.org_id = %s""", (project_id, org_id))


def project_events(project_id: int, limit: int = 60) -> list[dict]:
    return q("""SELECT * FROM video_project_events
                 WHERE project_id = %s ORDER BY at DESC, id DESC LIMIT %s""",
             (project_id, limit))


def project_jobs(project_id: int, limit: int = 30) -> list[dict]:
    """The jobs belonging to this project, found through the idempotency key.

    `video._queue` derives the key as `video:{project_id}:{stage}`, which is also what makes a
    double click cheap. Reading jobs back through the same derivation means this page needs no
    extra column and cannot disagree with the queue about which job is which.
    """
    return q("""SELECT id, kind, status, attempts, max_attempts, run_after, last_error,
                       created_at, updated_at
                  FROM jobs
                 WHERE idempotency_key LIKE %s
                 ORDER BY created_at DESC LIMIT %s""", (f"video:{project_id}:%", limit))


def stalled_heavy_jobs(org_id: int) -> dict | None:
    """The oldest queued heavy video job for this org, when it is old enough to be a symptom.

    Returns None when nothing is waiting or nothing has waited long. This is the measurement the
    module docstring promises instead of reading `JOB_EXCLUDE_KINDS`: a deployment can be
    configured to hand heavy work to a worker that was never started, and only the queue knows.
    """
    if not HEAVY_VIDEO_KINDS:
        return None
    row = one("""SELECT kind, count(*) AS waiting,
                        max(extract(epoch FROM (now() - created_at)))::bigint AS oldest_seconds
                   FROM jobs
                  WHERE org_id = %s AND status = 'queued' AND kind = ANY(%s)
                  GROUP BY kind
                  ORDER BY oldest_seconds DESC
                  LIMIT 1""", (org_id, list(HEAVY_VIDEO_KINDS)))
    if not row or int(row["oldest_seconds"] or 0) < STALLED_AFTER_SECONDS:
        return None
    return row


# ---------------- rendering helpers ----------------

def _pill(status: str) -> str:
    return f'<span class="pill {STATUS_PILL.get(status, "")}">{esc(status)}</span>'


def _ago(seconds: float | int | None) -> str:
    """A duration a person reads, from a number of seconds."""
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _rendered(project: dict) -> str:
    """Whether the render stage produced anything, and how many vertical cuts.

    A named helper rather than an expression inside the listing's f-string: the vertical cuts
    live in `short_asset_ids`, an array, and formatting a count from an array inside a nested
    f-string is how that listing becomes unreadable.
    """
    if not project.get("main_asset_id"):
        return "no"
    shorts = int(project.get("shorts") or 0)
    return "yes" if not shorts else f"yes +{shorts} short"


def _quality_warnings(project) -> str:
    """Why a finished video is below its usual quality (no GPU: fallback voice, no AI shots,
    no music), so it is not approved without anyone noticing."""
    art = project.get("artefacts") or {}
    notes = {str((art.get(k) or {}).get("warning") or "") for k in ("voiceover", "render")}
    notes.discard("")
    if not notes:
        return ""
    return ('<div class="card warnbox" style="margin-top:8px"><b>Made without the GPU.</b> '
            + " ".join(esc(n) for n in sorted(notes))
            + " Re-run the voiceover stage to remake it with the GPU voice, AI shots and "
              "music.</div>")


def _stage_strip(project: dict) -> str:
    """The pipeline as a row of stages, with the pending one marked.

    `video_projects.stage` holds the stage that runs *next*, so everything before it in
    `video.STAGES` is done and everything after has not started. Rendering it as one strip means
    an operator sees how far a project got without reading the event list.
    """
    stage = project["stage"]
    try:
        position = video.STAGES.index(stage)
    except ValueError:
        position = 0
    cells = []
    for index, name in enumerate(video.STAGES):
        if index < position:
            cls, mark = "ok", "done"
        elif index == position:
            cls = "bad" if project["status"] == "blocked" else "warn"
            mark = project["status"]
        else:
            cls, mark = "", "pending"
        cells.append(f'<td><div class="pill {cls}">{esc(name)}</div>'
                     f'<div class=muted style="font-size:11px">{esc(mark)}</div></td>')
    return f"<table class=strip><tr>{''.join(cells)}</tr></table>"


def _json_block(label: str, value) -> str:
    """Pretty-printed JSON in a collapsed block.

    Every artefact gets one of these as well as whatever structured rendering it has. The
    structured half is for the common case; this is the half that still works when a stage adds
    a key nobody has written a renderer for yet, which is the normal state of a pipeline under
    development.
    """
    if value in (None, {}, []):
        return ""
    try:
        text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return (f"<details><summary class=muted>{esc(label)}</summary>"
            f'<pre style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(text)}</pre>'
            f"</details>")


def _asset_link(asset_id, label: str) -> str:
    """A link into the media library, which already renders probe output and variants.

    Linking rather than re-rendering: the library is the one place that knows how to show an
    asset, and a second renderer here would be a second thing to keep correct.
    """
    if not asset_id:
        return f'<span class=muted>{esc(label)}: none</span>'
    return (f'{esc(label)}: <a href="/admin/media/{int(asset_id)}">asset #{int(asset_id)}</a> '
            f'<a class=muted href="/admin/media/{int(asset_id)}/download">download</a>')


def _pillar_options(selected: str = "") -> str:
    return "".join(
        f'<option value="{esc(key)}"{" selected" if key == selected else ""}>'
        f'{esc(key)} &mdash; {esc(why)}</option>'
        for key, why in video.PILLARS.items())


def _stage_options() -> str:
    """Only the re-runnable stages. `review` and `done` are terminal, and `video.retry_stage`
    raises on them, so offering them would be offering an error."""
    return "".join(f'<option value="{esc(s)}">{esc(s)}</option>'
                   for s in video.STAGES if s not in ("review", "done"))


def _flash(msg: str, error: str) -> str:
    out = ""
    if error:
        out += f'<div class="card bad">{esc(error)}</div>'
    if msg:
        out += f'<div class="card ok">{esc(msg)}</div>'
    return out


def _autopilot_run(project_id: int) -> dict | None:
    """The Generate-with-AI run that will file this video by itself, if there is one."""
    try:
        return one("""SELECT id, status FROM autopilot_runs WHERE video_project_id = %s
                       ORDER BY id DESC LIMIT 1""", (project_id,))
    except Exception:  # noqa: BLE001 - the table predates nothing here, but never break the page
        return None


def _filed_items(project: dict) -> list[dict]:
    """Posts made from this project. A post links to its media asset, not to the project (an
    item has exactly one source), so the project keeps the ids it sent."""
    ids = [int(i) for i in ((project.get("artefacts") or {}).get("filed_item_ids") or [])]
    if not ids:
        return []
    return q("""SELECT id, title, status FROM social_content_items
                 WHERE id = ANY(%s) AND org_id = %s ORDER BY id""", (ids, project["org_id"]))


def _file_card(project: dict, render: dict, seo: dict, user) -> str:
    """Send a finished cut to the Review inbox, for videos started from this page.

    Videos started from Generate with AI are filed by autopilot once they finish; this card says
    so rather than offering a second, duplicate filing.
    """
    if project["stage"] not in ("review", "done") or project["status"] == "cancelled":
        return ""
    from . import social
    filed = _filed_items(project)
    filed_html = "".join(
        f'<li><a href="/admin/publishing/{f["id"]}">#{f["id"]} {esc(f["title"])}</a> '
        f'{_pill(f["status"])}</li>' for f in filed)
    filed_html = f"<p>Already sent:</p><ul>{filed_html}</ul>" if filed_html else ""
    run = _autopilot_run(project["id"])
    if run and run["status"] == "rendering":
        return (f'<div class=card id=send-to-review><h3>Send to Review</h3><p class=muted>This video came from '
                f'Generate with AI, which sends it to the Review inbox by itself within a few '
                f'minutes.</p>{filed_html}</div>')
    if (user or {}).get("role") not in ("owner", "admin", "manager", "editor"):
        return f'<div class=card id=send-to-review><h3>Send to Review</h3>{filed_html or "<p class=muted>Not sent yet.</p>"}</div>'
    main_id = project.get("main_asset_id") or (render.get("main") or {}).get("asset_id")
    shorts = project.get("short_asset_ids") or []
    short_id = shorts[0] if shorts else (render.get("short") or {}).get("asset_id")
    cuts = ""
    if main_id:
        cuts += '<option value=main>Main cut (landscape, for YouTube)</option>'
    if short_id:
        cuts += ('<option value=short selected>Vertical short (Shorts, Reels, TikTok, '
                 'X, Telegram...)</option>')
    if not cuts:
        return ('<div class=card id=send-to-review><h3>Send to Review</h3><p class=muted>The render produced no '
                'video. Re-run the render stage below.</p></div>')
    dests = [d for d in social.list_destinations(project["org_id"]) if d["status"] == "active"]
    boxes = "".join(
        f'<label class=chk><input type=checkbox name=destination_ids value={d["id"]}> '
        f'{esc(d["platform"])} &middot; {esc(d["destination_name"])}</label><br>' for d in dests)
    if not boxes:
        boxes = ('<p class="muted">No active destinations yet. Connect YouTube, Instagram, '
                 'TikTok or another platform in <a href="/admin/pipeline/setup">Setup</a> '
                 'first.</p>')
    tags = seo.get("tags") or []
    hashtags = " ".join("#" + str(t).replace(" ", "") for t in tags[:5]
                        if str(t).replace(" ", "").isalnum())
    title = seo.get("title") or project.get("title") or project.get("topic") or ""
    text = (seo.get("short_text") or seo.get("description") or "").strip()
    if hashtags and hashtags not in text:
        text = f"{text}\n\n{hashtags}".strip()
    return f"""<div class=card id=send-to-review><h3>Send to Review</h3>{filed_html}
<p class=muted>Creates a post with this video in the Review inbox. Nothing is published until
it is approved there, and the text goes through the compliance check like any other post.</p>
<form method=post action="/admin/video/{project["id"]}/file" class=stack>
 <label>Which cut</label><select name=cut>{cuts}</select>
 <label>Title</label><input name=title maxlength=300 value="{esc(title)}" required>
 <label>Caption / description</label><textarea name=body rows=5>{esc(text)}</textarea>
 <label>Post to</label><div>{boxes}</div>
 <button type=submit>Send to Review</button>
</form></div>"""


def _back(path: str, *, msg: str = "", error: str = "") -> RedirectResponse:
    """Redirect with one of the two flash parameters, URL-encoded exactly once."""
    query = ""
    if error:
        query = "?error=" + urllib.parse.quote(str(error)[:400])
    elif msg:
        query = "?msg=" + urllib.parse.quote(str(msg)[:400])
    return RedirectResponse(path + query, status_code=303)


# ---------------- composition ----------------
#
# The render stage builds a visual track from whichever footage a campaign is pointed at. The
# choice lives in `video_projects.artefacts -> visual_source` and falls back to the
# `VIDEO_VISUAL_SOURCE` environment variable, which `video._visual_source` reads. Changing it is
# a pipeline state change, so it lives here next to the other operator actions rather than in
# whichever page happens to render the control: the FFmpeg composer section under
# `/admin/creative` calls this, and so could anything else.

#: What each source means, in terms of what it needs and how it fails. The help text matters
#: more than the label: three of the four can produce an empty visual track, and the one that
#: cannot is the default for exactly that reason.
VISUAL_SOURCES: dict[str, str] = {
    "mixed": "Your recordings lead and Pixabay stock fills the rest. The default, and the only "
             "choice that cannot fail for want of material.",
    "creative": "Footage this organisation actually produced (OBS recordings). Needs clips "
                "attached to this campaign.",
}


def set_visual_source(project_id: int, org_id: int, source: str, *,
                      actor_id: int | None = None) -> dict:
    """Point a campaign's visual track at a source of footage.

    Written into the project's own artefacts rather than a column, because that is where
    `video._visual_source` already looks and adding a column would mean two places to read. The
    merge is `||` on the jsonb, so this cannot drop another stage's output.

    Does not re-run anything. Changing the source on a project that has already rendered has no
    effect until the render stage runs again, and saying so on the page is better than silently
    queueing an expensive job because somebody changed a dropdown.
    """
    if source not in VISUAL_SOURCES:
        raise ValueError(f"{source!r} is not a visual source this pipeline understands")
    row = one("""UPDATE video_projects
                    SET artefacts = artefacts || %s::jsonb, updated_at = now()
                  WHERE id = %s AND org_id = %s
                  RETURNING id, stage, status""",
              (json.dumps({"visual_source": source}), project_id, org_id))
    if row is None:
        raise ValueError(f"no such video project: {project_id}")
    video._event(project_id, org_id, "broll", "started",
                 f"Visual source set to {source}" +
                 (f" by user {actor_id}." if actor_id else "."))
    return {"project_id": project_id, "visual_source": source}


def composition_blockers(project: dict, clip_count: int) -> list[str]:
    """What would stop this campaign rendering now, in the order an operator should fix it.

    Separate from the render action because the page needs to *show* this before anybody clicks.
    A render that fails after thirty seconds of FFmpeg is a worse way to learn the voiceover is
    missing than a sentence on the page.
    """
    problems: list[str] = []
    artefacts = project.get("artefacts") or {}
    if not (artefacts.get("script") or {}).get("narration"):
        problems.append("There is no script yet, so there is nothing to narrate or subtitle. "
                        "Run the script stage first.")
    if not (artefacts.get("voiceover") or {}).get("key"):
        problems.append("There is no voiceover, and the render needs its duration to time the "
                        "visual track. Run the voiceover stage first.")
    source = str(artefacts.get("visual_source") or "mixed")
    if source == "creative" and clip_count == 0:
        problems.append("The source is set to this organisation's own footage and no clips are "
                        "attached to this campaign. Record with OBS, generate Veo scenes, or "
                        "clip a recording with Vizard, then attach them to this campaign.")
    ffmpeg_ok, ffmpeg_why = video.ffmpeg_available()
    if not ffmpeg_ok:
        problems.append(f"FFmpeg is not available on this host: {ffmpeg_why}")
    if project.get("status") == "cancelled":
        problems.append("This campaign is cancelled. Nothing will run for it.")
    return problems


# ---------------- the overview ----------------

@router.get("/admin/video", response_class=HTMLResponse)
def video_overview(user=Depends(require_viewer), msg: str = "", error: str = ""):
    """The pipeline overview: what the host can do, what is in flight, and the form that starts
    a project.

    `viewer`, so anyone in the admin area can see a blocked project and the reason. The form is
    rendered for every role because hiding it would make the page lie about what exists; the
    POST behind it is `editor`, which is where the decision belongs.
    """
    org_id = require_org()
    # The worker's own report when one is live: the API image deliberately has no voice engine,
    # so probing this host would flag gaps the worker does not have.
    from . import settings as _settings
    engine = _settings.video_engine()
    if engine["where"] == "worker":
        caps = {k: (bool(v[0]), str(v[1])) for k, v in (engine["caps"] or {}).items()
                if isinstance(v, (list, tuple)) and len(v) == 2}
        cap_where = "the media worker (from its latest heartbeat)"
    else:
        caps = video.capabilities()
        cap_where = "this host (no media worker is reporting)"
    projects = list_projects(org_id)
    stalled = stalled_heavy_jobs(org_id)

    counts = one("""SELECT count(*) AS total,
                           count(*) FILTER (WHERE status IN ('queued', 'running')) AS active,
                           count(*) FILTER (WHERE status = 'blocked') AS blocked,
                           count(*) FILTER (WHERE status = 'awaiting_review') AS review,
                           count(*) FILTER (WHERE status = 'awaiting_script') AS scripts,
                           count(*) FILTER (WHERE status = 'ready') AS ready
                      FROM video_projects WHERE org_id = %s""", (org_id,)) or {}

    spend = one("""SELECT coalesce(sum(input_tokens), 0) AS input_tokens,
                          coalesce(sum(output_tokens), 0) AS output_tokens
                     FROM video_project_events
                    WHERE org_id = %s AND at >= date_trunc('month', now())""",
                (org_id,)) or {}

    kpis = "".join(
        f'<div class="card kpi"><div class=l>{esc(label)}</div><div class=v>{value}</div></div>'
        for label, value in (
            ("Projects", int(counts.get("total") or 0)),
            ("In flight", int(counts.get("active") or 0)),
            ("Scripts to approve", int(counts.get("scripts") or 0)),
            ("Blocked", int(counts.get("blocked") or 0)),
            ("Awaiting review", int(counts.get("review") or 0)),
            ("Ready", int(counts.get("ready") or 0)),
            ("Model tokens this month",
             f'{int(spend.get("input_tokens") or 0) + int(spend.get("output_tokens") or 0):,}'),
        ))

    cap_rows = "".join(
        f'<tr><td class=muted>{esc(name)}</td><td>{"ok" if ok else "<b>missing</b>"}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc(why)}</td></tr>'
        for name, (ok, why) in caps.items())

    warning = ""
    if stalled:
        warning = (
            f'<div class="card bad"><b>Heavy stages are not being picked up.</b> '
            f'{int(stalled["waiting"])} <code>{esc(stalled["kind"])}</code> job(s) queued, the '
            f'oldest for {esc(_ago(stalled["oldest_seconds"]))}. '
            f'{esc(", ".join(HEAVY_VIDEO_KINDS))} run on the media worker, not on the API: '
            f'either no worker container is running or it is not ticking these kinds. '
            f'Projects will sit at this stage until it is.</div>')

    rows = "".join(
        f'<tr><td><a href="/admin/video/{p["id"]}">#{p["id"]}</a></td>'
        f'<td>{esc(p["title"] or p["topic"] or "(auto topic)")}</td>'
        f'<td class=muted>{esc(p["pillar"])}</td>'
        f'<td class=muted>{esc(p["stage"])}</td>'
        f'<td>{_pill(p["status"])}</td>'
        f'<td class=muted>{_rendered(p)}</td>'
        f'<td class=muted>{esc(p["created_by_name"] or "")}</td>'
        f'<td class=muted>{p["created_at"]:%Y-%m-%d %H:%M}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc((p["last_error"] or "")[:120])}'
        f'</td></tr>'
        for p in projects)
    if not rows:
        rows = ('<tr><td colspan=9 class=muted>No video projects yet. Starting one queues the '
                'research stage immediately.</td></tr>')

    body = f"""{_flash(msg, error)}{warning}
<div class=grid>{kpis}</div>

<div class=card>
  <h3>Start a project</h3>
  <p class=muted>The topic is optional. Leave it empty and the research stage picks one inside
  the pillar, which is the mode the pipeline was built around. Starting a project queues the
  research stage straight away and spends model credit, so this is an editor action.</p>
  <form method=post action="/admin/video/new" class=stack>
    <label>Topic <input name=topic maxlength=500
      placeholder="leave empty to let the research stage choose"></label>
    <label>Pillar <select name=pillar>{_pillar_options("educational")}</select></label>
    <label>Full script (optional): paste your own and it is narrated word for word
      <textarea name=script rows=10 maxlength=60000 style="width:100%"
        placeholder="Leave empty to have the research and script stages write one. Paste the complete narration here to use yours instead (at least 60 words)."></textarea></label>
    <label>Direction for the AI (optional): tone, visuals, audience
      <textarea name=direction rows=3 maxlength=2000 style="width:100%"
        placeholder="e.g. calm explainer for Indian beginners; dark trading-desk visuals; keep the Short on the fees example"></textarea></label>
    <label>Length <select name=length>
<option value="">From the topic, else long (9-11 min)</option>
<option value="short">Short: under a minute (Short/Reel)</option>
<option value="standard">Standard: 3-5 minutes</option>
<option value="long">Long: 9-11 minutes</option></select></label>
    <label>Narrator <select name=voice>{looks.voice_options()}</select></label>
    <label>Look</label>{looks.theme_picker("theme", looks.DEFAULT_THEME)}
    <label>AI footage style <select name=ai_style>{looks.ai_style_options()}</select></label>
    <label>Video style <select name=engine>
<option value="storyboard">Storyboard: scene-by-scene motion graphics, product screens, word-by-word captions (recommended)</option>
<option value="classic">Classic: narration over stock footage</option></select></label>
    <label class=chk><input type=checkbox name=approve_script value=1 checked> Show me the
      script and scenes first; nothing is voiced or rendered until I press Make the video
      (a pasted script still gets its scenes shown)</label>
    <button type=submit>Start project</button>
  </form>
</div>

<div class=card>
  <h3>Projects</h3>
  <table>
    <tr><th>#</th><th>Title</th><th>Pillar</th><th>Next stage</th><th>Status</th>
        <th>Rendered</th><th>Started by</th><th>Created</th><th>Last error</th></tr>
    {rows}
  </table>
</div>

<div class=card>
  <h3>Video engine capabilities</h3>
  <p class=muted>As reported by {esc(cap_where)}. Stock footage and the GPU are optional: without them
  B-roll falls back to a plain background, which still renders.</p>
  <table><tr><th>Capability</th><th>State</th><th>Detail</th></tr>{cap_rows}</table>
</div>
"""
    return HTMLResponse(admin_page("Video pipeline", body, active="video"))


@router.post("/admin/video/new", dependencies=[Depends(require_editor)])
async def video_new_route(request: Request):
    """Start a project. `editor`, because the research stage calls a paid model immediately.

    On its own path rather than a POST to `/admin/video` because one path declares one minimum
    role, and the overview is readable by `viewer`.
    """
    org_id = require_org()
    form = await request.form()
    topic = str(form.get("topic") or "").strip()
    pillar = str(form.get("pillar") or "educational").strip()
    script = str(form.get("script") or "")
    try:
        project = video.create_project(org_id=org_id, topic=topic, pillar=pillar,
                                       created_by=current_user()["id"], script=script,
                                       direction=str(form.get("direction") or ""),
                                       approve_script=bool(form.get("approve_script")),
                                       length=str(form.get("length") or ""),
                                       engine=str(form.get("engine") or ""),
                                       voice=str(form.get("voice") or ""),
                                       theme=str(form.get("theme") or ""),
                                       ai_style=str(form.get("ai_style") or ""))
    except ValueError as exc:
        return _back("/admin/video", error=str(exc))
    except Exception as exc:                                     # pragma: no cover - defensive
        log.exception("video project creation failed")
        return _back("/admin/video", error=f"Could not start the project: {exc}")
    audit("video.project.create", str(project["id"]),
          f"pillar={project['pillar']} topic={topic[:120] or '(auto)'}"
          + (" script=pasted" if script.strip() else ""))
    return RedirectResponse(f"/admin/video/{project['id']}", status_code=303)


# ---------------- one project ----------------

@router.get("/admin/video/{project_id}", response_class=HTMLResponse)
def video_detail(project_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    from . import reviewui, storyboardui
    """Everything known about one project: stage, status, artefacts, assets, events and jobs.

    The artefact sections render the keys the stages are documented to produce and additionally
    dump each artefact as JSON, so a stage that starts emitting something new is visible here
    before anybody writes a renderer for it.
    """
    org_id = require_org()
    project = get_project(project_id, org_id)
    if project is None:
        raise HTTPException(404, "No such video project.")

    art = project["artefacts"] or {}
    research = art.get("research") or {}
    script = art.get("script") or {}
    broll = art.get("broll") or {}
    render = art.get("render") or {}
    seo = art.get("seo") or {}
    voice = art.get("voiceover") or {}
    voice_short = art.get("voiceover_short") or {}
    narration = (script.get("narration") or art.get("narration_final") or "")
    warnings = art.get("compliance_warnings") or []

    sections = script.get("sections") or []
    section_rows = "".join(
        f'<tr><td class=muted>{index + 1}</td><td>{esc(str(s.get("label") or ""))}</td>'
        f'<td class=muted>{esc(str(s.get("broll") or ""))}</td>'
        f'<td class=muted>{esc(str(s.get("overlay") or ""))}</td></tr>'
        for index, s in enumerate(sections) if isinstance(s, dict))

    clips = broll.get("clips") or []
    clip_rows = "".join(
        f'<tr><td class=muted>{index + 1}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">'
        f'{esc(str(c.get("query") or c.get("source") or c.get("key") or c)[:120])}</td>'
        f'<td class=muted>{esc(str(c.get("provider") or broll.get("source") or ""))}</td></tr>'
        for index, c in enumerate(clips if isinstance(clips, list) else [])
        if isinstance(c, dict))

    warn_html = ""
    if warnings:
        items = "".join(f"<li>{esc(str(w))}</li>" for w in warnings)
        warn_html = f'<div class="card warn"><b>Compliance warnings</b><ul>{items}</ul></div>'

    compliance_html = _json_block("compliance decision", project["compliance"])

    events = project_events(project_id)
    event_rows = "".join(
        f'<tr><td class=muted>{e["at"]:%m-%d %H:%M:%S}</td><td class=muted>{esc(e["stage"])}</td>'
        f'<td>{_pill(e["outcome"]) if e["outcome"] != "ok" else "ok"}</td>'
        f'<td class=muted>{esc(str(e["seconds"] or ""))}</td>'
        f'<td class=muted>{(int(e["input_tokens"] or 0) + int(e["output_tokens"] or 0)) or ""}'
        f'</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc((e["detail"] or "")[:300])}</td>'
        f'</tr>'
        for e in events)
    if not event_rows:
        event_rows = '<tr><td colspan=6 class=muted>No events recorded yet.</td></tr>'

    job_rows = "".join(
        f'<tr><td class=muted>{j["id"]}</td><td class=muted>{esc(j["kind"])}</td>'
        f'<td>{_pill(j["status"])}</td>'
        f'<td class=muted>{int(j["attempts"] or 0)}/{int(j["max_attempts"] or 0)}</td>'
        f'<td class=muted>{j["run_after"]:%m-%d %H:%M}</td>'
        f'<td class=muted style="overflow-wrap:anywhere">{esc((j["last_error"] or "")[:200])}'
        f'</td></tr>'
        for j in project_jobs(project_id))
    if not job_rows:
        job_rows = '<tr><td colspan=6 class=muted>No jobs for this project.</td></tr>'

    shorts = project["short_asset_ids"] or []
    asset_html = "<br>".join(
        [_asset_link(project["main_asset_id"], "Main cut"),
         _asset_link((render.get("thumbnail") or {}).get("asset_id"), "Thumbnail")]
        + [_asset_link(a, f"Short {i + 1}") for i, a in enumerate(shorts)])

    seo_html = ""
    if seo:
        tags = seo.get("tags") or []
        seo_html = f"""<div class=card>
  <h3>Upload package</h3>
  <p><b>{esc(str(seo.get("title") or ""))}</b></p>
  <pre style="white-space:pre-wrap">{esc(str(seo.get("description") or ""))}</pre>
  <p class=muted>{esc(", ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags))}</p>
  <p class=muted>Short title: {esc(str(seo.get("short_title") or ""))}</p>
  {_json_block("seo artefact", seo)}
</div>"""

    status = project["status"]
    body = f"""{_flash(msg, error)}
<div class=card>
  <div class=row>
    <h3 style="margin:0">#{project["id"]} {esc(project["title"] or project["topic"]
                                               or "(auto topic)")}</h3>
    {_pill(status)}
  </div>
  <p class=muted>{esc(STATUS_HELP.get(status, ""))}</p>
  <p class=muted>Pillar <b>{esc(project["pillar"])}</b> &middot; next stage
     <b>{esc(project["stage"])}</b> &middot; started by
     {esc(project["created_by_name"] or "unknown")} on
     {project["created_at"]:%Y-%m-%d %H:%M} &middot; updated
     {project["updated_at"]:%Y-%m-%d %H:%M}</p>
  {reviewui.CSS}{reviewui.steps_html(reviewui.journey(project))}
  <details><summary class=muted>Pipeline stages</summary>{_stage_strip(project)}</details>
  {f'<div class="card bad" style="margin-top:8px">{esc(project["last_error"])}</div>'
     if project["last_error"] else ""}
  {_quality_warnings(project)}
  <p><a href="/admin/video">&larr; all projects</a></p>
</div>

{reviewui.preview_card(project, user)}

{storyboardui.storyboard_card(project, user) or _script_approval_card(project, script, warnings)}

{warn_html}

{_file_card(project, render, seo, user)}

<div class=card>
  <h3>Operator actions</h3>
  <p class=muted>Re-running a stage clears the old job's idempotency key first, so a deliberate
  re-run queues new work instead of returning the completed job. Editing the narration does not
  mark the project compliant: the new text goes back through the compliance stage, so an edit
  that removes one blocking phrase and introduces another is caught rather than trusted.</p>
  <form method=post action="/admin/video/{project["id"]}/retry" class=row>
    <select name=stage>{_stage_options()}</select>
    <button type=submit>Re-run stage</button>
  </form>
  <form method=post action="/admin/video/{project["id"]}/cancel" class=row
        onsubmit="return confirm('Cancel this project and its queued jobs?')">
    <button type=submit class=danger>Cancel project</button>
  </form>
</div>

<div class=card>
  <h3>Narration</h3>
  <p class=muted>{len(narration.split())} words, roughly
     {esc(str(art.get("estimated_minutes") or round(len(narration.split()) / 145, 1)))} minutes
     at the configured speaking rate.</p>
  <form method=post action="/admin/video/{project["id"]}/narration" class=stack>
    <textarea name=narration rows=14 style="width:100%">{esc(narration)}</textarea>
    <button type=submit>Save and re-check compliance</button>
  </form>
</div>

<div class=card>
  <h3>Assets</h3>
  <p>{asset_html}</p>
  <p class=muted>Voiceover: {esc(str(voice.get("duration_s") or "none"))}s main,
     {esc(str(voice_short.get("duration_s") or "none"))}s short.</p>
  {_json_block("render artefact", render)}
</div>

<div class=card>
  <h3>Script beats</h3>
  <table><tr><th>#</th><th>Label</th><th>B-roll cue</th><th>Overlay</th></tr>
  {section_rows or '<tr><td colspan=4 class=muted>No script yet.</td></tr>'}</table>
  {_json_block("script artefact", script)}
</div>

<div class=card>
  <h3>B-roll</h3>
  <p class=muted>{esc(str(broll.get("note") or "Nothing gathered yet."))}</p>
  <table><tr><th>#</th><th>Clip</th><th>Source</th></tr>
  {clip_rows or '<tr><td colspan=3 class=muted>No clips.</td></tr>'}</table>
  {_json_block("broll artefact", broll)}
</div>

{seo_html}

<div class=card>
  <h3>Research</h3>
  <p class=muted>{esc(str(research.get("topic") or ""))}</p>
  {_json_block("research artefact", research)}
  {compliance_html}
</div>

<div class=card>
  <h3>Stage events</h3>
  <table><tr><th>At</th><th>Stage</th><th>Outcome</th><th>Seconds</th><th>Tokens</th>
             <th>Detail</th></tr>{event_rows}</table>
</div>

<div class=card>
  <h3>Jobs</h3>
  <p class=muted>Found through the idempotency key <code>video:{project["id"]}:&lt;stage&gt;</code>,
  which is how the pipeline queues them.</p>
  <table><tr><th>Job</th><th>Kind</th><th>Status</th><th>Attempts</th><th>Runs after</th>
             <th>Last error</th></tr>{job_rows}</table>
</div>
"""
    return HTMLResponse(admin_page(f"Video project #{project['id']}", body, active="video"))


def _script_approval_card(project: dict, script: dict, warnings: list) -> str:
    """The one decision a paused project needs: approve (or edit and approve) its script."""
    if project["status"] != "awaiting_script":
        return ""
    narration = str(script.get("narration") or "")
    words = len(narration.split())
    hook = str(script.get("short_hook") or "")
    warn = ("<p class=muted>Compliance notes: " + esc("; ".join(str(w) for w in warnings))
            + "</p>") if warnings else ""
    return f"""<div class="card" style="border:2px solid #4F8CFF">
  <h3>Approve the script, then the video is made</h3>
  <p class=muted>{words} words, about {round(words / 145, 1)} minutes spoken. Edit anything
  below; your edit is re-checked for compliance and the video then starts without asking
  again.</p>{warn}
  <form method=post action="/admin/video/{project["id"]}/approve-script" class=stack>
    <textarea name=narration rows=16 style="width:100%">{esc(narration)}</textarea>
    {f'<p class=muted><b>The Short (vertical) uses:</b> {esc(hook)}</p>' if hook else ""}
    <button type=submit class=ok>Approve script and make the video</button>
  </form>
</div>"""


@router.post("/admin/video/{project_id}/approve-script", dependencies=[Depends(require_editor)])
async def video_approve_script_route(project_id: int, request: Request):
    """Approve the paused script and start the voiceover, footage and render."""
    org_id = require_org()
    if get_project(project_id, org_id) is None:
        raise HTTPException(404, "No such video project.")
    form = await request.form()
    try:
        outcome = video.approve_script(project_id, actor_id=current_user()["id"],
                                       narration=str(form.get("narration") or ""))
    except ValueError as exc:
        return _back(f"/admin/video/{project_id}", error=str(exc))
    audit("video.script.approve", str(project_id), outcome)
    return _back(f"/admin/video/{project_id}", msg=(
        "Script approved. The voiceover, footage and render are running now."
        if outcome == "started" else
        "Edited script approved. It is being re-checked for compliance, then the video is "
        "made straight away."))


@router.post("/admin/video/{project_id}/retry", dependencies=[Depends(require_editor)])
async def video_retry_route(project_id: int, request: Request):
    """Re-run one stage. `editor`: every re-runnable stage either calls a model or burns worker
    CPU."""
    org_id = require_org()
    if get_project(project_id, org_id) is None:
        raise HTTPException(404, "No such video project.")
    form = await request.form()
    stage = str(form.get("stage") or "").strip()
    try:
        video.retry_stage(project_id, stage, actor_id=current_user()["id"])
    except ValueError as exc:
        return _back(f"/admin/video/{project_id}", error=str(exc))
    audit("video.stage.retry", str(project_id), stage)
    return _back(f"/admin/video/{project_id}", msg=f"Queued a re-run of the {stage} stage.")


@router.post("/admin/video/{project_id}/narration", dependencies=[Depends(require_editor)])
async def video_narration_route(project_id: int, request: Request):
    """Replace the narration and send it back through compliance.

    Empty text is refused here rather than in the pipeline: `edit_narration` would happily store
    an empty string and the compliance stage would then block on a script that is not there,
    which is a confusing way to learn you submitted a blank form.
    """
    org_id = require_org()
    if get_project(project_id, org_id) is None:
        raise HTTPException(404, "No such video project.")
    form = await request.form()
    narration = str(form.get("narration") or "").strip()
    if not narration:
        return _back(f"/admin/video/{project_id}",
                     error="The narration was empty, so nothing was saved.")
    video.edit_narration(project_id, narration, actor_id=current_user()["id"])
    audit("video.narration.edit", str(project_id), f"{len(narration.split())} words")
    return _back(f"/admin/video/{project_id}",
                 msg="Narration saved. The compliance stage is re-running over the new text.")


@router.post("/admin/video/{project_id}/cancel", dependencies=[Depends(require_editor)])
def video_cancel_route(project_id: int):
    """Stop a project and its queued jobs. Artefacts and events are kept, because the reason a
    project was cancelled is usually visible in what it had already produced."""
    org_id = require_org()
    if get_project(project_id, org_id) is None:
        raise HTTPException(404, "No such video project.")
    video.cancel_project(project_id)
    audit("video.project.cancel", str(project_id), "")
    return _back(f"/admin/video/{project_id}", msg="Project cancelled and queued jobs stopped.")


@router.post("/admin/video/{project_id}/file", dependencies=[Depends(require_editor)])
async def video_file_route(project_id: int, request: Request):
    """Turn a finished cut into a post waiting in the Review inbox."""
    from . import publishing
    org_id = require_org()
    project = get_project(project_id, org_id)
    if project is None:
        raise HTTPException(404, "No such video project.")
    back = f"/admin/video/{project_id}"
    if project["stage"] not in ("review", "done") or project["status"] == "cancelled":
        return _back(back, error="This video has not finished rendering.")
    run = _autopilot_run(project_id)
    if run and run["status"] == "rendering":
        return _back(back, error="Generate with AI is filing this video itself.")
    form = await request.form()
    render = (project["artefacts"] or {}).get("render") or {}
    shorts = project["short_asset_ids"] or []
    if str(form.get("cut")) == "main":
        asset_id = project["main_asset_id"] or (render.get("main") or {}).get("asset_id")
    else:
        asset_id = (shorts[0] if shorts else None) or (render.get("short") or {}).get("asset_id")
    if not asset_id:
        return _back(back, error="That cut does not exist for this project.")
    try:
        ids = sorted({int(x) for x in form.getlist("destination_ids")})
    except ValueError:
        return _back(back, error="Unknown destination.")
    if not ids:
        return _back(back, error="Choose at least one destination to post to.")
    dests = q("""SELECT id, platform FROM social_destinations
                  WHERE org_id = %s AND id = ANY(%s) AND status = 'active'""", (org_id, ids))
    if len(dests) != len(ids):
        return _back(back, error="A chosen destination is not active in this workspace.")
    title = str(form.get("title") or "").strip()[:300] or (project["title"] or "Video")
    body = str(form.get("body") or "").strip()[:5000]
    user = current_user()
    try:
        item = publishing.create_item(
            org_id=org_id, creator=user, title=title, body=body, platforms=[],
            asset_id=int(asset_id),
            note=f"Sent to review from video project #{project_id}.",
            destinations=[{"destination_id": d["id"], "platform": d["platform"]} for d in dests])
    except (ValueError, HTTPException) as exc:
        return _back(back, error=f"Could not create the post: {getattr(exc, 'detail', exc)}")
    q("""UPDATE video_projects
            SET stage = 'done', status = 'ready', updated_at = now(),
                artefacts = jsonb_set(artefacts, '{filed_item_ids}',
                                      COALESCE(artefacts->'filed_item_ids', '[]'::jsonb)
                                      || to_jsonb(%s::bigint))
          WHERE id = %s AND org_id = %s""", (item["id"], project_id, org_id))
    audit("video.project.filed", str(project_id), f"item {item['id']}")
    return RedirectResponse(f"/admin/publishing/{item['id']}", status_code=303)
