"""Veo Video Studio: storyboard packs, the resumable generation job chain, cost, and the UI.

This module owns the rows, the jobs and the admin pages. `veo.py` owns the provider and knows
nothing about either. The split is the same one `storage.py` and `media.py` already make, and it
is what lets every provider rule be tested without a database and every orchestration rule be
tested without a provider.

WHY THE JOB CHAIN LOOKS LIKE THIS.

`jobs.LEASE_MINUTES` is 15 and `reap()` returns any claim older than that to the queue. A Veo
operation takes minutes and may take half an hour. A handler that submitted and then polled in a
loop would therefore lose its lease mid-flight, get reaped, be claimed by another tick, and
submit the same scene a second time -- and a second submission is a second charge, not a
duplicate log line.

So submission and polling are separate jobs and nothing ever blocks:

    veo_submit(scene)  claim 'queued' -> 'submitting', call Veo, store the operation name,
                       'processing', enqueue the first poll
    veo_poll(scene)    read the operation; not done -> enqueue the next poll and return;
                       done -> fetch the MP4, store it, register a media_asset, 'ready'

Each step is a few seconds of wall time. The state that survives between them is
`veo_scenes.provider_operation_id`, which is why a worker crash, a deploy or an expired lease
costs a poll interval rather than a generation.

THREE GUARDS AGAINST PAYING TWICE, BECAUSE ONE IS NOT ENOUGH.

1. `jobs.enqueue(idempotency_key=...)` returns the existing row instead of queueing a second
   job. Keys are derived, never random: `veo:scene:{id}:submit` and, for polls,
   `veo:scene:{id}:poll:{poll_count}` -- the counter is a column, so a repeated tick re-derives
   the key it already used and enqueues nothing.
2. The claim is a conditional UPDATE: `SET status='submitting' WHERE status='queued'`. Two
   workers racing past guard 1 cannot both get a row back, because only one UPDATE matches.
3. `uq_veo_scenes_slot` makes "scene 4 of pack 9" unique in the schema, so no planner bug can
   produce a second scene 4 to submit.

AND ONE CASE NO GUARD CAN FIX, HANDLED BY SAYING SO. A worker that dies after calling Veo but
before writing the operation name leaves a row in `submitting` that may already be charged and
whose operation cannot be found. `reap_stuck_submissions` moves it to `failed` with that written
in the error, rather than to `queued` where it would be charged again. An operator reconciles it
against the Google invoice; the application will not guess.

GENERATED FOOTAGE DOES NOT GET ITS OWN LIBRARY, RENDERER OR APPROVAL QUEUE.

A finished clip is a `media_assets` row with `origin='generated'`, exactly like a pipeline render
or an upload, so `/admin/media` lists it and `media.plan_variants` can target it. Composition is
`video.py`'s existing FFmpeg stage, which this module feeds by writing clip keys into the
project's `broll` artefact -- the render path does not know Veo exists. Publishing is
`publishing.create_item`, which runs `compliance.check` and opens the existing approval queue.
Nothing here publishes anything.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from . import jobs, media, storage, veo, video
from .auth import audit, current_user
from .common import require_admin, require_editor, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["veo"])

#: The default storyboard for a short advertisement. Beat labels, not prompts: the prompt for
#: each beat is written by `llm.py` against the real product facts, because a hardcoded prompt
#: would be a product claim living outside `product_facts.json`.
#:
#: `product_demo` is marked as the beat Veo must NOT generate. A model asked for a product
#: interface invents one, and an invented VyomQuant screen in an advertisement is a
#: misrepresentation of the product -- so that beat is filled from a real screen recording in
#: the media library and composed in by the existing render stage.
DEFAULT_STORYBOARD: tuple[tuple[str, str, bool], ...] = (
    ("hook", "Opening hook: an arresting cinematic image that earns two seconds of attention.",
     True),
    ("problem", "The problem a discretionary trader actually has, shown rather than stated.",
     True),
    ("introduce", "VyomQuant arrives: calm, systematic, deliberate. Abstract and atmospheric.",
     True),
    ("product_demo", "Real product footage. Not generated -- use a screen recording.", False),
    ("cta", "Closing shot with room for an overlaid call to action and the risk disclaimer.",
     True),
)

#: Scene statuses that still have worker work to do. Used for queue depth and for deciding
#: whether a pack is still `generating`.
ACTIVE_SCENE = ("queued", "submitting", "processing", "storing")

#: Scene statuses where a provider operation is live or money is already in flight. Narrower
#: than ACTIVE_SCENE on purpose: a `queued` scene has not been sent and has cost nothing, so
#: editing its prompt and re-queueing it is an ordinary operator action. Refusing that -- which
#: an earlier version did by reusing ACTIVE_SCENE here -- meant the only way to fix a prompt
#: before generating it was to cancel the scene and lose its slot.
IN_FLIGHT_SCENE = ("submitting", "processing", "storing")

#: Scene statuses nothing will move without an operator.
TERMINAL_SCENE = ("ready", "failed", "blocked", "cancelled")

STATUS_PILL = {
    "queued": "", "submitting": "warn", "processing": "warn", "storing": "warn",
    "ready": "ok", "failed": "bad", "blocked": "bad", "cancelled": "",
    "planning": "", "generating": "warn", "partial": "warn",
}

SCENE_STATUS_HELP = {
    "queued": "Not sent yet. Nothing is billable.",
    "submitting": "Being sent to Veo now.",
    "processing": "Veo is generating. Progress is polled on the job tick.",
    "storing": "Generated; being copied into media storage.",
    "ready": "In the media library and available to the renderer.",
    "failed": "Retries are exhausted or the provider failed. See the error.",
    "blocked": "Needs a person: configuration, prompt content, or budget.",
    "cancelled": "Stopped by an operator.",
}


# ---------------------------------------------------------------------------------------------
# reads, all organisation-scoped
# ---------------------------------------------------------------------------------------------
#
# Every query below carries `org_id = %s` and takes it from `require_org()`, which reads the
# signed-in user's row. No function here accepts an organisation as an argument, because an
# argument is a value a request can forge and a session column is not.

def get_pack(pack_id: int, org_id: int):
    return one("SELECT * FROM veo_scene_packs WHERE id = %s AND org_id = %s", (pack_id, org_id))


def scenes_of(pack_id: int, org_id: int) -> list[dict]:
    return q("""SELECT * FROM veo_scenes WHERE scene_pack_id = %s AND org_id = %s
                 ORDER BY scene_index""", (pack_id, org_id))


def list_packs(org_id: int, *, status: str = "", model: str = "", search: str = "",
               limit: int = 50) -> list[dict]:
    """Packs for the history table, with each one's scene tallies.

    The `ANY(%s)` placeholder for the active-status list sits in the SELECT, so its parameter
    comes first and the WHERE parameters follow in the order the clauses were appended.
    """
    where: list[str] = ["p.org_id = %s"]
    params: list[object] = [list(ACTIVE_SCENE), org_id]
    if status:
        where.append("p.status = %s")
        params.append(status)
    if model:
        where.append("p.model = %s")
        params.append(model)
    if search:
        where.append("(p.title ILIKE %s OR p.topic ILIKE %s)")
        needle = "%" + _like_escape(search) + "%"
        params += [needle, needle]
    params.append(max(1, min(int(limit), 200)))
    return q(f"""SELECT p.*,
                        count(s.id) AS scene_rows,
                        count(s.id) FILTER (WHERE s.status = 'ready') AS ready_rows,
                        count(s.id) FILTER (WHERE s.status IN ('failed','blocked')) AS bad_rows,
                        count(s.id) FILTER (WHERE s.status = ANY(%s)) AS active_rows
                   FROM veo_scene_packs p
                   LEFT JOIN veo_scenes s ON s.scene_pack_id = p.id
                  WHERE {' AND '.join(where)}
                  GROUP BY p.id
                  ORDER BY p.created_at DESC
                  LIMIT %s""", tuple(params))


def _like_escape(text: str) -> str:
    """Escape LIKE wildcards so a search for '100%' is not a search for '100<anything>'."""
    return re.sub(r"([%_\\])", r"\\\1", text or "")


def spend_summary(org_id: int) -> dict:
    """Cost roll-up, keeping estimate and confirmed charge distinct.

    Four numbers and they are not interchangeable:

    `estimated_submitted` is what the application believed it was spending at the moment it
    called the provider, summed over every submission including the ones that failed -- because
    a refused generation can still be billed, so excluding failures would understate the bill.

    `estimated_ready` is the part that produced a usable clip. The gap between the two is what
    was spent on nothing, which is the number that tells an operator a prompt needs work.

    `confirmed` sums `actual_cost_usd`, which nothing in this application writes from an
    estimate. The Veo API returns no per-request price, so a value there came from a person
    reconciling an invoice. It is almost always zero, and that is honest: the dashboard says
    "not reconciled" rather than showing an estimate under a heading that implies it is a bill.

    `unpriced` counts scenes whose estimate is NULL because no rate is configured. Reported
    separately so an estimate of $0.00 over 40 unpriced scenes cannot read as "this was free".
    """
    row = one("""SELECT
                   coalesce(sum(estimated_cost_usd) FILTER (WHERE event = 'submitted'), 0)
                     AS estimated_submitted,
                   count(*) FILTER (WHERE event = 'submitted') AS submissions,
                   count(*) FILTER (WHERE event = 'submitted'
                                      AND estimated_cost_usd IS NULL) AS unpriced,
                   coalesce(sum(billed_seconds) FILTER (WHERE event = 'submitted'), 0)
                     AS seconds_requested
                 FROM veo_usage_events WHERE org_id = %s""", (org_id,))
    scenes = one("""SELECT
                      coalesce(sum(estimated_cost_usd) FILTER (WHERE status = 'ready'), 0)
                        AS estimated_ready,
                      coalesce(sum(actual_cost_usd), 0) AS confirmed,
                      count(*) FILTER (WHERE status = 'ready') AS ready,
                      count(*) FILTER (WHERE status IN ('failed', 'blocked')) AS failed,
                      count(*) FILTER (WHERE status = ANY(%s)) AS active
                    FROM veo_scenes WHERE org_id = %s""", (list(ACTIVE_SCENE), org_id))
    out = dict(row or {})
    out.update(scenes or {})
    out["rates_configured"] = veo.rate_status()[0]
    return out


def pack_estimate(pack_id: int) -> tuple[float, int]:
    """(estimated USD this pack has actually committed, count of submissions with no rate).

    Read from `veo_usage_events` rather than from `veo_scenes`, and that is the correction that
    makes a budget mean anything. Two attempts to compute this from scene rows were both wrong:

    A sum over scenes "not queued or cancelled" counted the scene being checked, because the
    submit handler claims the row -- moving it out of `queued` -- *before* it checks the budget,
    and claiming first is what stops two workers submitting one scene. The first scene of a
    pack then blocked itself.

    Excluding that one scene fixed the self-count and left a worse bug: a scene blocked *by the
    budget* keeps its estimate and is no longer `queued`, so it counted as committed. Three
    scenes against a budget admitting two would block the third because the second's refusal
    had consumed budget it never spent.

    An event is written only when the provider has accepted a request, so summing events counts
    exactly what was sent -- once per attempt, retries included, failures included, because a
    refused generation can still be billed. A blocked scene writes no `submitted` event and so
    costs nothing, which is the truth.
    """
    row = one("""SELECT coalesce(sum(estimated_cost_usd), 0) AS spent,
                        count(*) FILTER (WHERE estimated_cost_usd IS NULL) AS unpriced
                   FROM veo_usage_events
                  WHERE scene_pack_id = %s AND event = 'submitted'""", (pack_id,))
    return float((row or {}).get("spent") or 0), int((row or {}).get("unpriced") or 0)


def _planned_estimate(pack_id: int) -> float | None:
    """What pressing Generate would cost: the sum over scenes still queued.

    None rather than 0.0 when every queued scene is unpriced, so the page can say "unknown".
    Genuinely zero queued scenes is 0.0, which is a different and true statement.
    """
    row = one("""SELECT coalesce(sum(estimated_cost_usd), 0) AS planned,
                        count(*) AS queued,
                        count(*) FILTER (WHERE estimated_cost_usd IS NULL) AS unpriced
                   FROM veo_scenes WHERE scene_pack_id = %s AND status = 'queued'""",
              (pack_id,))
    if row is None or not row["queued"]:
        return 0.0
    if row["unpriced"] == row["queued"]:
        return None
    return float(row["planned"])


def _plain_money(value) -> str:
    """Money for prose, where the HTML of `_money_or_unknown` would be out of place."""
    return "an unknown amount" if value is None else f"${float(value):,.2f}"


def ready_clips_for_project(project_id: int) -> list[dict]:
    """Stored Veo clips for a video project, in storyboard order.

    Read by `video._broll` so the existing render path can use generated footage without
    importing this module's concepts. Returns the same `{key, query}` shape the Pexels branch
    produces, which is why the renderer needs no branch of its own.
    """
    rows = q("""SELECT s.storage_key, s.label, s.scene_index, s.duration_actual_s
                  FROM veo_scenes s
                  JOIN veo_scene_packs p ON p.id = s.scene_pack_id
                 WHERE s.project_id = %s AND s.status = 'ready'
                   AND s.storage_key IS NOT NULL
                   AND p.status <> 'cancelled'
                 ORDER BY s.scene_index""", (project_id,))
    return [{"key": r["storage_key"], "query": r["label"] or f"scene {r['scene_index']}",
             "source": "veo", "duration_s": float(r["duration_actual_s"] or 0)}
            for r in rows]


# ---------------------------------------------------------------------------------------------
# storyboard planning
# ---------------------------------------------------------------------------------------------

def plan_storyboard(*, topic: str, objective: str, audience: str, visual_style: str,
                    scene_count: int) -> list[dict]:
    """Scene prompts for one campaign, from `llm.py` and the real product facts.

    Uses the existing Claude configuration and the existing brand brief. There is deliberately
    no second LLM configuration: `llm.BRAND_BRIEF` is built from `product_facts.json` and
    carries the "never claim a profit, return or win rate" rules, so a scene prompt written
    through it inherits them.

    Every returned prompt is re-checked with `veo.prompt_problems` afterwards. The model is
    instructed not to ask for interfaces, text or figures, and the check is what makes that an
    enforced rule rather than a request -- a prompt that slips through is marked `blocked` with
    the reason, so it reaches an operator instead of the provider.
    """
    from . import llm

    beats = list(DEFAULT_STORYBOARD[:scene_count])
    while len(beats) < scene_count:
        beats.append((f"beat{len(beats) + 1}", "An additional cinematic beat.", True))

    briefs = [{"label": label, "intent": intent, "generate": generate}
              for label, intent, generate in beats]

    data = llm.complete_json(f"""Write Veo video-generation prompts for a short VyomQuant
advertisement storyboard.

TOPIC: {topic or 'systematic crypto trading with VyomQuant'}
OBJECTIVE: {objective or 'introduce VyomQuant to systematic traders'}
AUDIENCE: {audience or 'Indian retail traders who already trade actively'}
VISUAL STYLE: {visual_style or 'clean, cinematic, restrained; deep blues and warm key light'}

BEATS, in order:
{json.dumps(briefs, ensure_ascii=False, indent=1)}

Each prompt describes ONE continuous cinematic shot for a text-to-video model: subject, action,
camera move, lens, lighting, mood, setting. 40-80 words. Present tense.

ABSOLUTE RULES. A prompt breaking any of these is rejected before it is sent, so do not write
one:
- Never ask for a screen, app, interface, dashboard, terminal, chart, graph or order book.
- Never ask for readable text, words, numbers, captions, logos, signs or watermarks of any kind.
  All text is overlaid later.
- Never ask for an account balance, portfolio value, profit, loss, P&L or any figure.
- Never ask for a win rate, return, ROI, backtest result or performance shape, including a
  line or candles going up.
- Never ask for a testimonial, a customer review, or a person praising anything.
- For a beat whose "generate" is false, return an empty prompt string: that beat is filled from
  a real screen recording, not generated.

Describe mood and human moments instead: hands, faces, light, weather, architecture, stillness,
motion, scale.

JSON key: scenes -- a list of objects with keys label, prompt, negative_prompt.
negative_prompt lists what to keep out of frame (for example "text, watermark, user interface,
charts, numbers").""", max_tokens=3000)

    produced = data.get("scenes") or []
    out: list[dict] = []
    for index, (label, intent, generate) in enumerate(beats, start=1):
        item = produced[index - 1] if index - 1 < len(produced) else {}
        prompt = str(item.get("prompt") or "").strip()
        out.append({
            "scene_index": index,
            "label": str(item.get("label") or label)[:80],
            "prompt": prompt,
            "negative_prompt": str(item.get("negative_prompt")
                                   or "text, watermark, user interface, charts, numbers")[:500],
            "generate": bool(generate) and bool(prompt),
            "intent": intent,
        })
    return out


# ---------------------------------------------------------------------------------------------
# creating a pack
# ---------------------------------------------------------------------------------------------

def create_pack(*, org_id: int, requested_by: int, title: str, topic: str, objective: str,
                audience: str, visual_style: str, platforms: list[str], model_tier: str,
                aspect_ratio: str, resolution: str, duration_seconds: int, scenes: list[dict],
                project_id: int | None = None, budget_usd: float | None = None,
                autostart: bool = False) -> dict:
    """Persist a storyboard and, optionally, queue its generation.

    Nothing is sent to the provider here even when `autostart` is true: the scenes are queued as
    jobs, and the worker submits them. That keeps the request that creates a pack cheap and
    non-billable, and it means a double-clicked form costs a second pack row rather than a
    second set of charges.

    `autostart=False` is the default and the recommended flow: an operator reads the prompts and
    the cost estimate on the pack page, then presses Generate. A cost estimate nobody read is
    not a cost control.
    """
    if not scenes:
        raise HTTPException(400, "A pack needs at least one scene.")
    ceiling = veo.max_scenes()
    if len(scenes) > ceiling:
        raise HTTPException(
            400, f"This pack has {len(scenes)} scenes; VEO_MAX_SCENES allows {ceiling}.")
    if aspect_ratio not in veo.ASPECT_RATIOS:
        raise HTTPException(400, f"{aspect_ratio} is not a supported aspect ratio.")
    if resolution not in veo.RESOLUTIONS:
        raise HTTPException(400, f"{resolution} is not a supported resolution.")
    if duration_seconds not in veo.DURATIONS:
        raise HTTPException(
            400, f"Veo 3.1 generates {', '.join(str(d) for d in veo.DURATIONS)} second clips.")
    if model_tier not in ("fast", "standard"):
        raise HTTPException(400, "Choose the fast or standard Veo model.")

    generated = [s for s in scenes if s.get("generate")]
    estimate = veo.estimate_cost_usd(model_tier, duration_seconds, len(generated))

    pack = one("""INSERT INTO veo_scene_packs
                    (org_id, project_id, title, topic, objective, audience, visual_style,
                     platforms, requested_by, model, model_tier, aspect_ratio, resolution,
                     scene_count, status, estimated_cost_usd, budget_usd)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'planning',%s,%s)
                  RETURNING *""",
               (org_id, project_id, title.strip()[:300], topic.strip()[:500],
                objective.strip()[:500], audience.strip()[:300], visual_style.strip()[:300],
                platforms or [], requested_by, veo.model_for(model_tier), model_tier,
                aspect_ratio, resolution, len(scenes), estimate, budget_usd))

    for scene in scenes:
        # A prompt that breaks the generation rules is stored `blocked` rather than refused, so
        # the operator sees which beat is wrong and can edit it. Storing it queued would let the
        # worker spend money on it.
        problems = veo.prompt_problems(scene.get("prompt") or "")
        if not scene.get("generate"):
            status, error = "blocked", (
                "This beat is filled from a real product recording, not generated. Attach the "
                "recording in the media library and compose it in.")
        elif problems:
            status, error = "blocked", ("This prompt asks Veo to invent something forbidden: "
                                        + "; ".join(f"{p.rule} ({p.match!r})"
                                                    for p in problems))
        else:
            status, error = "queued", None
        one("""INSERT INTO veo_scenes
                 (org_id, scene_pack_id, project_id, scene_index, label, prompt,
                  negative_prompt, model, model_tier, duration_seconds, aspect_ratio,
                  resolution, status, estimated_cost_usd, last_error)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (scene_pack_id, scene_index) DO NOTHING
               RETURNING id""",
            (org_id, pack["id"], project_id, int(scene["scene_index"]),
             str(scene.get("label") or "")[:80], (scene.get("prompt") or "")[:2000],
             (scene.get("negative_prompt") or "")[:500], veo.model_for(model_tier), model_tier,
             duration_seconds, aspect_ratio, resolution, status,
             veo.estimate_cost_usd(model_tier, duration_seconds, 1)
             if status == "queued" else None, error))

    audit("veo_pack_created", f"pack #{pack['id']}",
          f"{len(scenes)} scenes, {model_tier}, {aspect_ratio}, {duration_seconds}s")
    if autostart:
        start_pack(pack["id"], org_id)
    return get_pack(pack["id"], org_id)


def start_pack(pack_id: int, org_id: int) -> dict:
    """Queue every queued scene in a pack. The point at which spending is authorised.

    Refuses before enqueueing anything when the provider is not ready, so a pack cannot sit in
    `generating` with jobs that will each fail five times and back off for an hour against a
    missing environment variable.
    """
    pack = get_pack(pack_id, org_id)
    if pack is None:
        raise HTTPException(404, "No such scene pack.")
    if pack["status"] in ("cancelled",):
        raise HTTPException(400, "This pack was cancelled.")
    ok, problems = veo.ready()
    if not ok:
        raise HTTPException(400, "Veo is not ready on this deployment: " + " ".join(problems))

    pending = q("""SELECT id FROM veo_scenes
                    WHERE scene_pack_id = %s AND org_id = %s AND status = 'queued'
                    ORDER BY scene_index""", (pack_id, org_id))
    for scene in pending:
        _queue_submit(scene["id"], org_id)
    q("""UPDATE veo_scene_packs
            SET status = 'generating', started_at = coalesce(started_at, now()),
                last_error = NULL
          WHERE id = %s AND org_id = %s""", (pack_id, org_id))
    audit("veo_pack_started", f"pack #{pack_id}", f"{len(pending)} scene(s) queued")
    return {"pack_id": pack_id, "queued": len(pending)}


def _queue_submit(scene_id: int, org_id: int) -> None:
    jobs.enqueue("veo_submit", {"scene_id": scene_id}, org_id=org_id,
                 idempotency_key=f"veo:scene:{scene_id}:submit", max_attempts=3)


def _queue_poll(scene: dict) -> None:
    """Schedule the next status check.

    The key carries `poll_count`, so a repeated tick of the same poll job re-derives the key it
    already used and `jobs.enqueue` returns the existing row. A random key here would queue a
    second poll chain per tick and multiply status requests against the provider's quota.
    """
    jobs.enqueue("veo_poll", {"scene_id": scene["id"]}, org_id=scene["org_id"],
                 run_after_seconds=veo.poll_seconds(),
                 idempotency_key=f"veo:scene:{scene['id']}:poll:{scene['poll_count']}",
                 max_attempts=3)


def _usage(scene: dict | None, pack_id: int | None, org_id: int, event: str, *,
           actor_id: int | None = None, detail: str = "", estimate: float | None = None,
           seconds: int | None = None, model: str = "") -> None:
    q("""INSERT INTO veo_usage_events
           (org_id, scene_pack_id, scene_id, actor_id, event, model, billed_seconds,
            estimated_cost_usd, detail)
         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
      (org_id, pack_id, (scene or {}).get("id"), actor_id, event,
       model or (scene or {}).get("model") or "", seconds, estimate, detail[:2000]))


# ---------------------------------------------------------------------------------------------
# job handlers
# ---------------------------------------------------------------------------------------------

@jobs.handler("veo_submit")
def submit_scene_job(job: dict) -> dict:
    """Send one scene to Veo. The billable step, and the one with the strongest guard.

    The claim is `WHERE status = 'queued'`, so this returns without calling the provider when
    anything else already moved the row -- another worker, a cancellation, a retry that already
    ran. That conditional UPDATE is guard 2 of the three in the module docstring, and it is the
    one that holds when the other two have been bypassed.
    """
    scene_id = int(job["payload"]["scene_id"])
    claimed = one("""UPDATE veo_scenes
                        SET status = 'submitting', submitted_at = now(), last_error = NULL
                      WHERE id = %s AND status = 'queued'
                      RETURNING *""", (scene_id,))
    if claimed is None:
        current = one("SELECT status FROM veo_scenes WHERE id = %s", (scene_id,))
        return {"skipped": f"scene is {current['status'] if current else 'gone'}, not queued"}

    pack = one("SELECT * FROM veo_scene_packs WHERE id = %s", (claimed["scene_pack_id"],))
    if pack is None or pack["status"] == "cancelled":
        _terminal(claimed, "cancelled", "The pack was cancelled before this scene was sent.")
        return {"skipped": "pack cancelled"}

    # Budget, checked here rather than at creation because creation is not when money is spent
    # and because sibling scenes may have been submitted in between.
    committed, _unpriced = pack_estimate(pack["id"])
    mine = float(claimed["estimated_cost_usd"] or 0)
    if pack["budget_usd"] is not None and committed + mine > float(pack["budget_usd"]):
        _terminal(claimed, "blocked",
                  f"This scene would take the pack's committed estimate to "
                  f"${committed + mine:.2f}, over its ${float(pack['budget_usd']):.2f} budget. "
                  f"Raise the budget or drop a scene.")
        _roll_up(pack["id"])
        return {"blocked": "pack budget"}

    try:
        reference, reference_mime = _reference_bytes(claimed)
        request = veo.validate(
            prompt=claimed["prompt"],
            model_tier=claimed["model_tier"],
            duration_seconds=claimed["duration_seconds"],
            aspect_ratio=claimed["aspect_ratio"],
            resolution=claimed["resolution"],
            negative_prompt=claimed["negative_prompt"],
            reference_image=reference,
            reference_mime=reference_mime,
        )
        operation = veo.submit(request)
    except veo.VeoError as exc:
        return _handle_provider_error(claimed, exc, "submit")

    q("""UPDATE veo_scenes
            SET status = 'processing', provider_operation_id = %s, poll_count = 0,
                estimated_cost_usd = coalesce(%s, estimated_cost_usd), last_error = NULL
          WHERE id = %s""",
      (operation.name, request.estimated_cost_usd, scene_id))
    _usage(claimed, pack["id"], claimed["org_id"], "submitted",
           actor_id=pack["requested_by"], estimate=request.estimated_cost_usd,
           seconds=claimed["duration_seconds"], model=claimed["model"],
           detail=f"scene {claimed['scene_index']} submitted")
    _queue_poll(one("SELECT * FROM veo_scenes WHERE id = %s", (scene_id,)))
    return {"scene_id": scene_id, "submitted": True,
            "estimated_cost_usd": request.estimated_cost_usd}


@jobs.handler("veo_poll")
def poll_scene_job(job: dict) -> dict:
    """Read one operation; re-schedule, or finish it.

    Storing happens inline on completion rather than as a third job. The download and the S3
    put are bounded by one clip -- seconds, not minutes -- so they fit inside the lease, and a
    separate job would have to re-poll to recover the bytes, which for an inline-bytes response
    means asking the provider for the payload twice.
    """
    scene_id = int(job["payload"]["scene_id"])
    scene = one("SELECT * FROM veo_scenes WHERE id = %s", (scene_id,))
    if scene is None:
        return {"skipped": "scene no longer exists"}
    if scene["status"] != "processing":
        return {"skipped": f"scene is {scene['status']}, not processing"}

    pack = one("SELECT * FROM veo_scene_packs WHERE id = %s", (scene["scene_pack_id"],))
    if pack is not None and pack["status"] == "cancelled":
        veo.cancel(scene["provider_operation_id"] or "")
        _terminal(scene, "cancelled", "The pack was cancelled while this scene was generating.")
        return {"cancelled": scene_id}

    # Timeout is measured against the submission, not against this poll, so a chain of polls
    # cannot extend the budget indefinitely.
    age = one("""SELECT extract(epoch FROM now() - submitted_at) AS seconds
                   FROM veo_scenes WHERE id = %s""", (scene_id,))
    elapsed = float((age or {}).get("seconds") or 0)
    if elapsed > veo.operation_timeout_seconds():
        cancelled, why = veo.cancel(scene["provider_operation_id"] or "")
        _terminal(scene, "failed",
                  f"Veo did not finish inside {veo.operation_timeout_seconds()}s "
                  f"({int(elapsed)}s elapsed). {why} This scene is not resubmitted "
                  f"automatically, because the operation may already have been charged.")
        _usage(scene, scene["scene_pack_id"], scene["org_id"], "failed",
               detail="provider timeout", seconds=scene["duration_seconds"])
        _roll_up(scene["scene_pack_id"])
        return {"failed": scene_id, "reason": "timeout", "cancel_confirmed": cancelled}

    try:
        operation = veo.poll(scene["provider_operation_id"] or "")
    except veo.VeoError as exc:
        return _handle_provider_error(scene, exc, "poll")

    if not operation.done:
        q("UPDATE veo_scenes SET poll_count = poll_count + 1 WHERE id = %s", (scene_id,))
        _queue_poll(one("SELECT * FROM veo_scenes WHERE id = %s", (scene_id,)))
        return {"scene_id": scene_id, "still_running": True, "elapsed_s": int(elapsed)}

    if operation.error:
        status = "blocked" if operation.filtered else "failed"
        _terminal(scene, status, operation.error)
        _usage(scene, scene["scene_pack_id"], scene["org_id"],
               "blocked" if operation.filtered else "failed",
               detail=operation.error[:500], seconds=scene["duration_seconds"])
        _roll_up(scene["scene_pack_id"])
        return {status: scene_id}

    # Claim the store step, so two polls that both saw `done` cannot both store the clip and
    # register two media_assets rows for one generation.
    storing = one("""UPDATE veo_scenes SET status = 'storing'
                      WHERE id = %s AND status = 'processing' RETURNING *""", (scene_id,))
    if storing is None:
        return {"skipped": "another worker is already storing this scene"}
    try:
        stored = _store_scene(storing, operation)
    except Exception:
        # Back to `processing` so the next poll retries the download. Raising lets jobs.fail
        # apply backoff; the generation itself is finished and paid for, so retrying the
        # transfer is free and worth doing.
        q("""UPDATE veo_scenes SET status = 'processing', last_error = %s WHERE id = %s""",
          ("The clip was generated but could not be copied into media storage; retrying.",
           scene_id))
        raise
    _roll_up(scene["scene_pack_id"])
    return {"scene_id": scene_id, "ready": True, "asset_id": stored["asset_id"]}


def _reference_bytes(scene: dict) -> tuple[bytes | None, str]:
    """The optional first-frame image, read through the storage abstraction."""
    if not scene.get("reference_asset_id"):
        return None, ""
    asset = one("SELECT storage_key, mime FROM media_assets WHERE id = %s AND org_id = %s",
                (scene["reference_asset_id"], scene["org_id"]))
    if asset is None:
        raise veo.VeoRequestInvalid(
            "The reference image for this scene is no longer in the media library.")
    with storage.open_stream(asset["storage_key"]) as handle:
        return handle.read(veo.MAX_REFERENCE_IMAGE_BYTES + 1), asset["mime"]


def _store_scene(scene: dict, operation: veo.Operation) -> dict:
    """Retrieve the MP4, validate it, store it, and register a media_assets row.

    Every byte goes through `storage.save_path`, which derives the key, enforces the extension
    allow-list, checks the MP4 signature and computes the SHA-256 in the same pass. Nothing here
    talks to S3 directly, so a deployment that moves the media backend moves this too and the
    media library keeps one source of truth.
    """
    import tempfile
    from pathlib import Path

    payload = veo.fetch_video(operation)
    if not payload:
        raise veo.VeoProviderError("The generated video is empty.")

    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / f"veo-scene-{scene['id']}.mp4"
        local.write_bytes(payload)
        # Probed here, while the file is on local disk, for the reason video._store_asset
        # gives: a variant planner that has to fetch the clip back from storage to read its
        # dimensions is paying for information this moment already has. A host without ffprobe
        # stores the clip with null dimensions rather than losing it.
        try:
            probe = video.probe_media(local)
        except Exception as exc:  # noqa: BLE001 - metadata is not worth the clip
            log.warning("ffprobe unavailable for veo scene %s: %s", scene["id"],
                        type(exc).__name__)
            probe = {}
        stored = storage.save_path(
            local, org_id=scene["org_id"], kind="video",
            filename=f"veo-pack{scene['scene_pack_id']}-scene{scene['scene_index']:02d}.mp4")

    # `provider = 'veo'` is what makes a generated scene identifiable in the media library after
    # the fact. It matters more here than for any other provider: Veo footage is the only kind
    # that is both expensive and synthetic, so "which of these clips did a model invent, and
    # what did that cost" is a question the library has to be able to answer.
    asset = one(
        """INSERT INTO media_assets (org_id, kind, origin, provider, filename, mime, bytes,
                                     sha256, storage_key, width, height, duration_s,
                                     video_codec, audio_codec, probe, uploaded_by)
           VALUES (%s,'video','generated','veo',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (scene["org_id"], stored.filename, stored.mime, stored.bytes, stored.sha256,
         stored.key, probe.get("width"), probe.get("height"), probe.get("duration_s"),
         probe.get("video_codec"), probe.get("audio_codec"),
         json.dumps(probe.get("raw")) if probe.get("raw") else None,
         _requester_of(scene["scene_pack_id"])))

    q("""UPDATE veo_scenes
            SET status = 'ready', media_asset_id = %s, storage_key = %s,
                duration_actual_s = %s, width = %s, height = %s,
                completed_at = now(), last_error = NULL
          WHERE id = %s""",
      (asset["id"], stored.key, probe.get("duration_s"), probe.get("width"),
       probe.get("height"), scene["id"]))
    _usage(scene, scene["scene_pack_id"], scene["org_id"], "stored",
           detail=f"stored as media asset #{asset['id']}", model=scene["model"])
    _publish_clips_to_project(scene)
    return {"asset_id": asset["id"], "storage_key": stored.key, "bytes": stored.bytes}


def _requester_of(pack_id: int) -> int | None:
    row = one("SELECT requested_by FROM veo_scene_packs WHERE id = %s", (pack_id,))
    return row["requested_by"] if row else None


def _publish_clips_to_project(scene: dict) -> None:
    """Hand the pack's ready clips to the existing render pipeline.

    Written into `video_projects.artefacts -> broll -> clips`, which is the shape
    `video._render` already fetches and sequences. The renderer therefore needs no knowledge of
    Veo: a generated clip and a Pexels clip are the same kind of thing to it, which is what
    makes the mixed workflow work and what keeps there being one FFmpeg implementation.
    """
    if not scene.get("project_id"):
        return
    clips = ready_clips_for_project(scene["project_id"])
    if not clips:
        return
    note = f"{len(clips)} Veo scene(s) available to the renderer."
    q("""UPDATE video_projects
            SET artefacts = jsonb_set(artefacts, '{broll}', %s::jsonb, true),
                updated_at = now()
          WHERE id = %s""",
      (json.dumps({"clips": clips, "note": note, "source": "veo"}), scene["project_id"]))


def _terminal(scene: dict, status: str, error: str | None) -> None:
    q("""UPDATE veo_scenes SET status = %s, last_error = %s, completed_at = now()
          WHERE id = %s""", (status, (error or "")[:2000] or None, scene["id"]))


def _handle_provider_error(scene: dict, exc: veo.VeoError, phase: str) -> dict:
    """Route a provider failure to a retry or to a person.

    The branch is on the exception type, not on its text, because the two outcomes are
    different kinds of thing. A rate limit is retried: `jobs.fail` backs off exponentially,
    which is a better answer to a quota than any fixed sleep. A refusal, an invalid request or
    a missing credential is not retried at all -- the same request will fail the same way five
    more times, and in the submit phase each of those attempts can be a charge.
    """
    if exc.retryable:
        # Back to a claimable state so the retry can take it, and count the attempt so a
        # permanently rate-limited scene still terminates.
        q("""UPDATE veo_scenes
                SET status = CASE WHEN %s = 'submit' THEN 'queued' ELSE status END,
                    retry_count = retry_count + 1, last_error = %s
              WHERE id = %s""", (phase, str(exc)[:2000], scene["id"]))
        _usage(scene, scene["scene_pack_id"], scene["org_id"], "retried",
               detail=f"{phase}: {exc}"[:500])
        raise exc
    status = "blocked" if isinstance(
        exc, (veo.VeoNotConfigured, veo.VeoDependencyMissing, veo.VeoRequestInvalid,
              veo.VeoRefused)) else "failed"
    _terminal(scene, status, str(exc))
    _usage(scene, scene["scene_pack_id"], scene["org_id"],
           "blocked" if status == "blocked" else "failed", detail=f"{phase}: {exc}"[:500],
           seconds=scene["duration_seconds"] if phase == "submit" else None)
    _roll_up(scene["scene_pack_id"])
    return {status: scene["id"], "reason": type(exc).__name__}


def _roll_up(pack_id: int) -> None:
    """Recompute a pack's status from its scenes.

    `partial` is a real outcome and not a rounding of `ready`: a five-scene advertisement with
    four usable clips cannot be composed as intended, and telling an operator it is ready would
    hand them a cut with a hole in it.
    """
    counts = one("""SELECT count(*) AS total,
                           count(*) FILTER (WHERE status = 'ready') AS ready,
                           count(*) FILTER (WHERE status = ANY(%s)) AS active,
                           count(*) FILTER (WHERE status IN ('failed','blocked')) AS bad,
                           count(*) FILTER (WHERE status = 'cancelled') AS cancelled
                      FROM veo_scenes WHERE scene_pack_id = %s""",
                 (list(ACTIVE_SCENE), pack_id))
    if counts is None or not counts["total"]:
        return
    if counts["active"]:
        status = "generating"
    elif counts["ready"] == counts["total"]:
        status = "ready"
    elif counts["ready"]:
        status = "partial"
    elif counts["cancelled"] == counts["total"]:
        status = "cancelled"
    else:
        status = "failed"
    q("""UPDATE veo_scene_packs
            SET status = %s,
                completed_at = CASE WHEN %s THEN coalesce(completed_at, now())
                                    ELSE completed_at END
          WHERE id = %s AND status <> 'cancelled'""",
      (status, status in ("ready", "partial", "failed", "cancelled"), pack_id))


@jobs.handler("veo_reap")
def reap_stuck_submissions_job(job: dict) -> dict:
    """Fail scenes stranded mid-submission by a dead worker. See the module docstring.

    Not returned to `queued`, deliberately. A row in `submitting` may already have been charged
    with its operation name lost, so requeueing it would pay twice for one clip. Failing it with
    the reason stated is the honest outcome and leaves the reconciliation to a person.
    """
    stale = q("""UPDATE veo_scenes
                    SET status = 'failed', completed_at = now(), last_error = %s
                  WHERE status = 'submitting'
                    AND submitted_at < now() - make_interval(mins => %s)
                  RETURNING id, scene_pack_id, org_id, duration_seconds, model""",
              ("The worker handling this submission stopped before Veo returned an operation "
               "name. It may already have been charged, so it is not resubmitted "
               "automatically. Check the Google Cloud billing report for this period, then "
               "retry the scene if nothing was generated.",
               max(2, jobs.LEASE_MINUTES)))
    for scene in stale:
        _usage(scene, scene["scene_pack_id"], scene["org_id"], "failed",
               detail="stranded in submitting; possible untracked charge")
        _roll_up(scene["scene_pack_id"])
    return {"reaped": len(stale)}


# ---------------------------------------------------------------------------------------------
# operator actions
# ---------------------------------------------------------------------------------------------

def retry_scene(scene_id: int, org_id: int, *, prompt: str | None = None,
                actor_id: int | None = None) -> dict:
    """Re-run one scene without touching its siblings.

    The idempotency keys from the previous attempt are cleared first. `jobs.enqueue` would
    otherwise find the old `veo:scene:N:submit` key and return the completed job instead of
    queueing work -- correct for a duplicate request, wrong for a deliberate re-run. This is the
    same move `video.retry_stage` makes, for the same reason.
    """
    scene = one("SELECT * FROM veo_scenes WHERE id = %s AND org_id = %s", (scene_id, org_id))
    if scene is None:
        raise HTTPException(404, "No such scene.")
    if scene["status"] in IN_FLIGHT_SCENE:
        raise HTTPException(400, f"This scene is {scene['status']}; let it finish or cancel it.")

    new_prompt = (prompt or scene["prompt"]).strip()
    problems = veo.prompt_problems(new_prompt)
    if problems:
        raise HTTPException(400, "This prompt asks Veo to invent something forbidden: "
                            + "; ".join(f"{p.rule} ({p.match!r}) -- {p.guidance}"
                                        for p in problems))
    ok, why = veo.ready()
    if not ok:
        raise HTTPException(400, "Veo is not ready on this deployment: " + " ".join(why))

    # A single % because this is a parameter VALUE, not SQL text. `db.q` always passes a
    # parameter tuple, so a literal percent inside the *statement* needs doubling; one inside a
    # bound value does not, and doubling it here would match nothing.
    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key LIKE %s AND status IN ('done','failed','cancelled')""",
      (f"veo:scene:{scene_id}:%",))
    q("""UPDATE veo_scenes
            SET status = 'queued', prompt = %s, provider_operation_id = NULL, poll_count = 0,
                retry_count = retry_count + 1, last_error = NULL, completed_at = NULL,
                submitted_at = NULL,
                estimated_cost_usd = %s
          WHERE id = %s""",
      (new_prompt[:2000],
       veo.estimate_cost_usd(scene["model_tier"], scene["duration_seconds"], 1), scene_id))
    _usage(scene, scene["scene_pack_id"], org_id, "retried", actor_id=actor_id,
           detail="operator retry" + (" with an edited prompt" if prompt else ""))
    _queue_submit(scene_id, org_id)
    q("""UPDATE veo_scene_packs SET status = 'generating', completed_at = NULL
          WHERE id = %s AND status <> 'cancelled'""", (scene["scene_pack_id"],))
    audit("veo_scene_retried", f"scene #{scene_id}", f"pack #{scene['scene_pack_id']}")
    return {"scene_id": scene_id, "queued": True}


def cancel_scene(scene_id: int, org_id: int, *, actor_id: int | None = None) -> dict:
    scene = one("SELECT * FROM veo_scenes WHERE id = %s AND org_id = %s", (scene_id, org_id))
    if scene is None:
        raise HTTPException(404, "No such scene.")
    if scene["status"] in TERMINAL_SCENE:
        raise HTTPException(400, f"A {scene['status']} scene cannot be cancelled.")
    confirmed, why = veo.cancel(scene["provider_operation_id"] or "")
    _terminal(scene, "cancelled", f"Cancelled by an operator. {why}")
    q("""UPDATE jobs SET status = 'cancelled', updated_at = now()
          WHERE status = 'queued' AND idempotency_key LIKE %s""",
      (f"veo:scene:{scene_id}:%",))
    _usage(scene, scene["scene_pack_id"], org_id, "cancelled", actor_id=actor_id, detail=why)
    _roll_up(scene["scene_pack_id"])
    audit("veo_scene_cancelled", f"scene #{scene_id}", why)
    return {"scene_id": scene_id, "provider_confirmed": confirmed}


def cancel_pack(pack_id: int, org_id: int, *, actor_id: int | None = None) -> dict:
    pack = get_pack(pack_id, org_id)
    if pack is None:
        raise HTTPException(404, "No such scene pack.")
    live = q("""SELECT * FROM veo_scenes
                 WHERE scene_pack_id = %s AND org_id = %s AND status = ANY(%s)""",
             (pack_id, org_id, list(ACTIVE_SCENE)))
    for scene in live:
        confirmed, why = veo.cancel(scene["provider_operation_id"] or "")
        _terminal(scene, "cancelled", f"Pack cancelled by an operator. {why}")
        _usage(scene, pack_id, org_id, "cancelled", actor_id=actor_id, detail=why)
    for scene in live:
        q("""UPDATE jobs SET status = 'cancelled', updated_at = now()
              WHERE status = 'queued' AND idempotency_key LIKE %s""",
          (f"veo:scene:{scene['id']}:%",))
    q("""UPDATE veo_scene_packs SET status = 'cancelled', completed_at = now()
          WHERE id = %s AND org_id = %s""", (pack_id, org_id))
    audit("veo_pack_cancelled", f"pack #{pack_id}", f"{len(live)} scene(s) stopped")
    return {"pack_id": pack_id, "stopped": len(live)}


def send_to_approval(pack_id: int, org_id: int, user) -> dict:
    """Hand a finished pack to the existing compliance and approval workflow.

    This is the only path from generated footage to anything public, and it is
    `publishing.create_item` -- the same function a studio draft and an uploaded video use. That
    function runs `compliance.check` on the copy, creates one `social_platform_targets` row per
    destination in `draft`, and records a `social_approvals` row. Approval and publishing
    authorisation stay in `publishing.py`, where `can_approve` already encodes the
    second-reviewer policy and the reviewer role floor.

    Nothing is published here. There is no auto-publish path from this module at all.
    """
    pack = get_pack(pack_id, org_id)
    if pack is None:
        raise HTTPException(404, "No such scene pack.")
    if pack["status"] not in ("ready", "partial"):
        raise HTTPException(
            400, f"This pack is {pack['status']}. Generate its scenes before sending it for "
                 f"review.")
    scenes = [s for s in scenes_of(pack_id, org_id) if s["status"] == "ready"]
    if not scenes:
        raise HTTPException(400, "This pack has no generated scene to review.")
    platforms = list(pack["platforms"] or [])
    if not platforms:
        raise HTTPException(400, "Choose at least one destination on the pack first.")

    from . import publishing

    body = (pack["topic"] or pack["title"] or "").strip()
    item = publishing.create_item(
        org_id=org_id, creator=user, title=pack["title"] or f"Veo campaign #{pack_id}",
        body=body, platforms=platforms,
        asset_id=scenes[0]["media_asset_id"], video_project_id=pack["project_id"])
    audit("veo_pack_submitted_for_review", f"pack #{pack_id}",
          f"publishing item #{item['id']}")
    return item


# ---------------------------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------------------------
#
# Every route carries a role dependency, which `test_prop_route_roles` enforces across the whole
# application. Reading is `viewer`: a generated clip and its cost are things anyone in the admin
# area may see. Spending money is `editor`, and the budget is `admin`, because raising a ceiling
# is a different decision from working inside it.

@router.get("/admin/veo", response_class=HTMLResponse)
def veo_home(user=Depends(require_viewer), status: str = "", model: str = "",
             search: str = "", msg: str = "", error: str = ""):
    """Provider status, spend, and the generation history.

    Renders with Veo disabled and with no rows, which is the normal state of a fresh deployment
    and the state `test_an_owner_is_never_refused` exercises. Nothing on this page performs a
    provider call: status comes from `veo.capabilities()`, which reads configuration and the
    local credential chain only, so the page cannot be slow because Google is.
    """
    org_id = require_org()
    caps = veo.capabilities()
    spend = spend_summary(org_id)
    packs = list_packs(org_id, status=status, model=model, search=search)
    ok, _problems = veo.ready()

    cards = "".join(
        f'<div class="card kpi"><div class=l>{esc(label)}</div><div class=v>{value}</div></div>'
        for label, value in (
            ("Scenes ready", spend.get("ready") or 0),
            ("In flight", spend.get("active") or 0),
            ("Failed or blocked", spend.get("failed") or 0),
            ("Submissions", spend.get("submissions") or 0),
        ))

    return admin_page("Veo Video Studio", f"""<h1>Veo Video Studio</h1>
<p class=muted>Google Veo 3.1 generates <strong>cinematic footage</strong>. Product interface,
readable text, logos, figures, disclaimers and calls to action are overlaid during rendering from
real recordings and real brand assets &mdash; never generated. Prompts asking for those are
refused before anything is sent.</p>
{_flash(msg, error)}
{_provider_card(caps)}
<div class=grid>{cards}</div>
{_spend_card(spend)}
<div class="card row">
  <div><a class=btn href="/admin/veo/new">New campaign</a></div>
  <div class=muted style="align-self:center">{'' if ok else
    'Generation is unavailable until the provider status above is green.'}</div>
</div>
{_history_card(packs, status, model, search)}
{_rendering_card()}""", "veo")


def _provider_card(caps: dict[str, tuple[bool, str]]) -> str:
    rows = "".join(
        f"<tr><td>{esc(name.replace('_', ' ').title())}</td>"
        f"<td><span class=\"pill {'ok' if ok else 'bad'}\">"
        f"{'ready' if ok else 'not ready'}</span></td>"
        f"<td class=muted style=\"max-width:520px;overflow-wrap:anywhere\">{esc(why)}</td></tr>"
        for name, (ok, why) in caps.items())
    return (f"<div class=card><h2>Provider status</h2>"
            f"<p class=muted>Configuration variable <em>names</em> only. No credential, project "
            f"identifier or key is shown on this page or written to a log.</p>"
            f"<table><tr><th>Check</th><th>State</th><th>Detail</th></tr>{rows}</table></div>")


def _spend_card(spend: dict) -> str:
    def money(value) -> str:
        return f"${float(value or 0):,.2f}"

    unpriced = int(spend.get("unpriced") or 0)
    caveat = (f"<p class=muted><strong>{unpriced} submission(s) have no configured rate</strong>, "
              f"so the estimate below excludes them. An unknown cost is not a zero cost.</p>"
              if unpriced else "")
    confirmed = float(spend.get("confirmed") or 0)
    return f"""<div class=card><h2>Cost</h2>
{caveat}
<table>
  <tr><th>Measure</th><th>Amount</th><th>What it is</th></tr>
  <tr><td>Estimated, all submissions</td><td>{money(spend.get('estimated_submitted'))}</td>
      <td class=muted>Configured rate &times; seconds requested, including generations that
      produced nothing. An estimate, not a bill.</td></tr>
  <tr><td>Estimated, usable clips</td><td>{money(spend.get('estimated_ready'))}</td>
      <td class=muted>The part that produced a stored clip. The gap above is spend on
      nothing.</td></tr>
  <tr><td>Provider-reported</td><td class=muted>not available</td>
      <td class=muted>The Veo API returns no per-request price, so there is nothing to
      record.</td></tr>
  <tr><td>Invoice-confirmed</td>
      <td>{money(confirmed) if confirmed else '<span class=muted>not reconciled</span>'}</td>
      <td class=muted>Written only by a person reconciling the Google Cloud bill. Never derived
      from an estimate.</td></tr>
  <tr><td>Seconds requested</td><td>{int(spend.get('seconds_requested') or 0)}</td>
      <td class=muted>Video-seconds asked of the provider.</td></tr>
</table></div>"""


def _rendering_card() -> str:
    """Says plainly whether this host can compose a video at all.

    Required by the brief and by the deployment reality: the production API host has no FFmpeg
    on purpose, so generated scenes accumulate as clips that cannot be cut together until a
    worker exists. A dashboard that stayed silent about that would let an operator generate a
    campaign they cannot finish.
    """
    caps = video.capabilities()
    rows = "".join(
        f"<tr><td>{esc(name)}</td>"
        f"<td><span class=\"pill {'ok' if ok else 'bad'}\">"
        f"{'available' if ok else 'unavailable'}</span></td>"
        f"<td class=muted style=\"max-width:520px;overflow-wrap:anywhere\">{esc(str(why))}</td>"
        f"</tr>"
        for name, (ok, why) in caps.items())
    ffmpeg_ok = caps["ffmpeg"][0]
    banner = "" if ffmpeg_ok else (
        "<p class=muted><strong>This host cannot render.</strong> Veo scenes can still be "
        "generated and stored; sequencing them into a finished cut with voiceover, subtitles, "
        "branding and a call to action happens on the media worker. See "
        "<code>docker-compose.worker.yml</code>.</p>")
    return (f"<div class=card><h2>Rendering capability</h2>{banner}"
            f"<table><tr><th>Dependency</th><th>State</th><th>Detail</th></tr>{rows}</table>"
            f"</div>")


def _history_card(packs: list[dict], status: str, model: str, search: str) -> str:
    options = "".join(
        f'<option value="{s}" {"selected" if s == status else ""}>{s or "any"}</option>'
        for s in ("", "planning", "generating", "ready", "partial", "failed", "cancelled"))
    rows = "".join(_pack_row(p) for p in packs) or \
        '<tr><td colspan=8 class=muted>No campaigns yet.</td></tr>'
    return f"""<div class=card><h2>Generation history</h2>
<form class=row method=get style="margin-bottom:12px">
  <div><label>Status</label><select name=status style="width:auto">{options}</select></div>
  <div><label>Model</label><input name=model value="{esc(model)}" placeholder="any"></div>
  <div><label>Search</label><input name=search value="{esc(search)}"
       placeholder="title or topic"></div>
  <button class=ghost style="align-self:flex-end">Filter</button>
</form>
<table><tr><th>#</th><th>Campaign</th><th>Status</th><th>Model</th><th>Format</th>
<th>Scenes</th><th>Est. cost</th><th>Created</th></tr>{rows}</table></div>"""


def _pack_row(pack: dict) -> str:
    """One history row. The scene tally shows failures beside successes, never only the total:
    'ready 4/5' and 'ready 4/5, 1 failed' are the same fraction and different situations."""
    tally = f"{pack['ready_rows']}/{pack['scene_rows']} ready"
    if pack["bad_rows"]:
        tally += f", {pack['bad_rows']} failed"
    if pack["active_rows"]:
        tally += f", {pack['active_rows']} in flight"
    return (
        f'<tr><td><a href="/admin/veo/{pack["id"]}">#{pack["id"]}</a></td>'
        f"<td>{esc(pack['title'] or pack['topic'] or 'untitled')}</td>"
        f'<td><span class="pill {STATUS_PILL.get(pack["status"], "")}">'
        f"{esc(pack['status'])}</span></td>"
        f"<td class=muted>{esc(pack['model_tier'])}</td>"
        f"<td class=muted>{esc(pack['aspect_ratio'])} {esc(pack['resolution'])}</td>"
        f"<td class=muted>{esc(tally)}</td>"
        f"<td class=muted>{_money_or_unknown(pack['estimated_cost_usd'])}</td>"
        f"<td class=muted>{pack['created_at']:%d %b %H:%M}</td></tr>")


def _money_or_unknown(value) -> str:
    """An estimate, or the word unknown. Never 0.00 standing in for an absent rate."""
    if value is None:
        return "<span class=muted>unknown</span>"
    return f"${float(value):,.2f}"


@router.get("/admin/veo/new", response_class=HTMLResponse)
def new_pack_form(user=Depends(require_editor), error: str = "", project_id: int = 0):
    org_id = require_org()
    ok, problems = veo.ready()
    rate_ok, rate_why = veo.rate_status()
    projects = q("""SELECT id, title, topic FROM video_projects
                     WHERE org_id = %s AND status <> 'cancelled'
                     ORDER BY created_at DESC LIMIT 25""", (org_id,))
    project_options = "".join(
        f'<option value="{p["id"]}" {"selected" if p["id"] == project_id else ""}>'
        f'#{p["id"]} {esc((p["title"] or p["topic"] or "untitled")[:60])}</option>'
        for p in projects)
    # Destinations come from media.PLATFORM_SPECS, which is also what publishing.create_item
    # validates against. Reading the same table means a destination offered here cannot be one
    # the approval workflow would then reject.
    platform_boxes = "".join(
        f'<label style="font-weight:400"><input type=checkbox name=platforms value="{key}"> '
        f'{esc(spec.label)}</label> '
        for key, spec in sorted(media.PLATFORM_SPECS.items()))
    blocker = "" if ok else (
        "<div class=card><h2>Generation is unavailable</h2><ul>"
        + "".join(f"<li class=muted>{esc(p)}</li>" for p in problems)
        + "</ul><p class=muted>A storyboard can still be planned and saved; its scenes stay "
          "queued until the provider is ready.</p></div>")

    return admin_page("New Veo campaign", f"""<h1>New Veo campaign</h1>
{_flash("", error)}
{blocker}
<div class=card>
<p class=muted>{esc(veo.REGION_NOTE)}</p>
{'' if rate_ok else f'<p class=muted><strong>Cost estimates unavailable.</strong> {esc(rate_why)}</p>'}
<form method=post action="/admin/veo/new">
  <label>Campaign title</label><input name=title required maxlength=300>
  <label>Topic</label><input name=topic maxlength=500
    placeholder="what this campaign is about">
  <label>Objective</label><input name=objective maxlength=500
    placeholder="what the viewer should do or understand">
  <label>Target audience</label><input name=audience maxlength=300
    placeholder="Indian retail traders who already trade actively">
  <label>Visual style</label><input name=visual_style maxlength=300
    placeholder="clean, cinematic, restrained; deep blues and warm key light">
  <label>Video project (optional)</label>
  <select name=project_id><option value="0">none &mdash; footage only</option>
  {project_options}</select>
  <label>Destinations</label><div class=row>{platform_boxes}</div>
  <label>Model</label>
  <select name=model_tier>
    <option value="fast">Veo 3.1 Fast &mdash; cheaper, quicker</option>
    <option value="standard">Veo 3.1 Standard &mdash; higher fidelity</option>
  </select>
  <label>Aspect ratio</label>
  <select name=aspect_ratio>
    <option value="9:16">9:16 portrait &mdash; Reels, Shorts</option>
    <option value="16:9">16:9 landscape &mdash; YouTube</option>
  </select>
  <label>Resolution</label>
  <select name=resolution>{"".join(
      f'<option value="{r}" {"selected" if r == veo.default_resolution() else ""}>{r}</option>'
      for r in veo.RESOLUTIONS)}</select>
  <label>Seconds per scene</label>
  <select name=duration_seconds>{"".join(
      f'<option value="{d}" {"selected" if d == 8 else ""}>{d}</option>'
      for d in veo.DURATIONS)}</select>
  <label>Scenes</label>
  <select name=scene_count>{"".join(
      f'<option value="{n}" {"selected" if n == min(5, veo.max_scenes()) else ""}>{n}</option>'
      for n in range(1, veo.max_scenes() + 1))}</select>
  <label>Campaign budget in USD (optional)</label>
  <input name=budget_usd type=number step="0.01" min="0"
    placeholder="leave empty for no pack ceiling">
  <p class=muted>Scene prompts are drafted from the product facts, then shown for review. Nothing
  is sent to Veo and nothing is billable until you press Generate on the next page.</p>
  <button>Plan storyboard</button>
</form></div>""", "veo")


@router.post("/admin/veo/new")
def create_pack_route(
    user=Depends(require_editor),
    title: str = Form(...), topic: str = Form(""), objective: str = Form(""),
    audience: str = Form(""), visual_style: str = Form(""), project_id: int = Form(0),
    platforms: list[str] = Form(default=[]), model_tier: str = Form("fast"),
    aspect_ratio: str = Form("9:16"), resolution: str = Form("720p"),
    duration_seconds: int = Form(8), scene_count: int = Form(5),
    budget_usd: str = Form(""),
):
    org_id = require_org()
    try:
        scenes = plan_storyboard(
            topic=topic, objective=objective, audience=audience, visual_style=visual_style,
            scene_count=max(1, min(int(scene_count), veo.max_scenes())))
    except Exception as exc:  # noqa: BLE001 - the model call is the only thing that fails here
        log.exception("veo storyboard planning failed")
        return RedirectResponse(
            f"/admin/veo/new?error=The+storyboard+could+not+be+drafted+"
            f"({type(exc).__name__}).+Check+ANTHROPIC_API_KEY.", status_code=303)

    budget = None
    if (budget_usd or "").strip():
        try:
            budget = max(0.0, float(budget_usd))
        except ValueError:
            budget = None

    pack = create_pack(
        org_id=org_id, requested_by=user["id"], title=title, topic=topic, objective=objective,
        audience=audience, visual_style=visual_style,
        platforms=[p for p in platforms if p], model_tier=model_tier,
        aspect_ratio=aspect_ratio, resolution=resolution,
        duration_seconds=int(duration_seconds), scenes=scenes,
        project_id=project_id or None, budget_usd=budget)
    return RedirectResponse(f"/admin/veo/{pack['id']}", status_code=303)


@router.get("/admin/veo/{pack_id}", response_class=HTMLResponse)
def pack_page(pack_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    org_id = require_org()
    pack = get_pack(pack_id, org_id)
    if pack is None:
        raise HTTPException(404, "No such scene pack.")
    scenes = scenes_of(pack_id, org_id)
    committed, unpriced = pack_estimate(pack_id)
    ok, problems = veo.ready()
    generatable = [s for s in scenes if s["status"] == "queued"]

    # Three different numbers, kept apart because they answer different questions. The planned
    # estimate is what pressing Generate would cost and is the figure R3.5 requires *before*
    # spending; the committed estimate is what has already been sent, successes and failures
    # alike; the budget is the ceiling. Rendering only the committed figure, as an earlier
    # version did, showed "$0.00" on a pack nobody had generated yet -- which reads as free.
    planned = _planned_estimate(pack_id)
    committed_line = ("nothing committed yet" if not committed
                      else f"committed ${committed:,.2f}")
    budget_line = (
        f"Planned {_plain_money(planned)} for the scenes still queued; {committed_line}"
        + (f"; budget ${float(pack['budget_usd']):,.2f}" if pack["budget_usd"] is not None
           else "; no pack budget set")
        + (f". {unpriced} scene(s) have no configured rate and are excluded from these figures."
           if unpriced else "."))

    actions = []
    if generatable and ok:
        actions.append(
            f'<form method=post action="/admin/veo/{pack_id}/generate">'
            f'<button>Generate {len(generatable)} scene(s)</button></form>')
    if pack["status"] in ("ready", "partial"):
        actions.append(
            f'<form method=post action="/admin/veo/{pack_id}/review">'
            f'<button>Send for compliance review</button></form>')
    if pack["status"] not in ("cancelled",):
        actions.append(
            f'<form method=post action="/admin/veo/{pack_id}/cancel">'
            f'<button class=ghost>Cancel campaign</button></form>')

    return admin_page(f"Veo campaign #{pack_id}", f"""
<h1>{esc(pack['title'] or pack['topic'] or f'Campaign #{pack_id}')}</h1>
<p class=muted>Pack #{pack_id} &middot;
<span class="pill {STATUS_PILL.get(pack['status'], '')}">{esc(pack['status'])}</span> &middot;
{esc(pack['model'])} &middot; {esc(pack['aspect_ratio'])} {esc(pack['resolution'])}</p>
{_flash(msg, error)}
<div class=card><h2>Budget</h2><p class=muted>{esc(budget_line)}</p>
{'' if ok else '<p class=muted><strong>Generation unavailable:</strong> '
 + esc(' '.join(problems)) + '</p>'}</div>
<div class="card row">{''.join(actions) or '<span class=muted>No actions available.</span>'}</div>
{_scenes_card(pack, scenes)}
{_pack_history_card(pack_id, org_id)}""", "veo")


def _scenes_card(pack: dict, scenes: list[dict]) -> str:
    rows = "".join(_scene_row(pack, s) for s in scenes) or \
        '<tr><td colspan=7 class=muted>No scenes.</td></tr>'
    return f"""<div class=card><h2>Scenes</h2>
<p class=muted>Each scene is one independently billed Veo operation. Retrying one does not
regenerate the others.</p>
<table><tr><th>#</th><th>Beat</th><th>Prompt</th><th>Status</th><th>Clip</th>
<th>Est. cost</th><th></th></tr>{rows}</table></div>"""


def _scene_row(pack: dict, scene: dict) -> str:
    clip = ("<span class=muted>&mdash;</span>" if not scene["media_asset_id"]
            else f'<a href="/admin/media/{scene["media_asset_id"]}">asset '
                 f'#{scene["media_asset_id"]}</a>')
    error = (f'<div class=muted style="max-width:420px;overflow-wrap:anywhere">'
             f'{esc(scene["last_error"])}</div>' if scene["last_error"] else "")
    retries = (f"<div class=muted>{scene['retry_count']} retries</div>"
               if scene["retry_count"] else "")
    buttons = []
    if scene["status"] in TERMINAL_SCENE and scene["status"] != "cancelled":
        buttons.append(
            f'<form method=post action="/admin/veo/scene/{scene["id"]}/retry">'
            f'<button class=ghost style="padding:4px 10px">Retry</button></form>')
    if scene["status"] in ACTIVE_SCENE:
        buttons.append(
            f'<form method=post action="/admin/veo/scene/{scene["id"]}/cancel">'
            f'<button class=ghost style="padding:4px 10px">Cancel</button></form>')
    return (
        f"<tr><td>{scene['scene_index']}</td>"
        f"<td>{esc(scene['label'])}</td>"
        f"<td style=\"max-width:420px;overflow-wrap:anywhere\">{esc(scene['prompt'][:320])}"
        f"{error}</td>"
        f"<td><span class=\"pill {STATUS_PILL.get(scene['status'], '')}\" "
        f"title=\"{esc(SCENE_STATUS_HELP.get(scene['status'], ''))}\">"
        f"{esc(scene['status'])}</span>{retries}</td>"
        f"<td>{clip}</td>"
        f"<td class=muted>{_money_or_unknown(scene['estimated_cost_usd'])}</td>"
        f"<td>{''.join(buttons)}</td></tr>")


def _pack_history_card(pack_id: int, org_id: int) -> str:
    rows = q("""SELECT e.*, u.name AS actor FROM veo_usage_events e
                 LEFT JOIN users u ON u.id = e.actor_id
                WHERE e.scene_pack_id = %s AND e.org_id = %s
                ORDER BY e.at DESC LIMIT 60""", (pack_id, org_id))
    body = "".join(
        f"<tr><td class=muted>{r['at']:%d %b %H:%M}</td><td>{esc(r['event'])}</td>"
        f"<td class=muted>{esc(r['actor'] or 'worker')}</td>"
        f"<td class=muted>{_money_or_unknown(r['estimated_cost_usd'])}</td>"
        f"<td class=muted style=\"max-width:480px;overflow-wrap:anywhere\">"
        f"{esc(r['detail'])}</td></tr>"
        for r in rows) or '<tr><td colspan=5 class=muted>Nothing yet.</td></tr>'
    return (f"<div class=card><h2>Spend and outcome trail</h2>"
            f"<p class=muted>Append-only. A retried scene appears once per attempt, so the cost "
            f"of attempts that produced nothing is visible.</p>"
            f"<table><tr><th>When</th><th>Event</th><th>Who</th><th>Est.</th>"
            f"<th>Detail</th></tr>{body}</table></div>")


@router.post("/admin/veo/{pack_id}/generate")
def generate_route(pack_id: int, user=Depends(require_editor)):
    org_id = require_org()
    try:
        result = start_pack(pack_id, org_id)
    except HTTPException as exc:
        return RedirectResponse(f"/admin/veo/{pack_id}?error={_qs(exc.detail)}",
                                status_code=303)
    note = f"{result['queued']} scene(s) queued for generation."
    return RedirectResponse(f"/admin/veo/{pack_id}?msg={_qs(note)}", status_code=303)


@router.post("/admin/veo/{pack_id}/cancel")
def cancel_pack_route(pack_id: int, user=Depends(require_editor)):
    org_id = require_org()
    result = cancel_pack(pack_id, org_id, actor_id=user["id"])
    return RedirectResponse(
        f"/admin/veo/{pack_id}?msg={_qs('Campaign cancelled.')}", status_code=303)


@router.post("/admin/veo/{pack_id}/review")
def review_route(pack_id: int, user=Depends(require_editor)):
    org_id = require_org()
    try:
        item = send_to_approval(pack_id, org_id, user)
    except HTTPException as exc:
        return RedirectResponse(f"/admin/veo/{pack_id}?error={_qs(exc.detail)}",
                                status_code=303)
    return RedirectResponse(f"/admin/publishing/{item['id']}", status_code=303)


@router.post("/admin/veo/scene/{scene_id}/retry")
def retry_scene_route(scene_id: int, user=Depends(require_editor), prompt: str = Form("")):
    org_id = require_org()
    scene = one("SELECT scene_pack_id FROM veo_scenes WHERE id = %s AND org_id = %s",
                (scene_id, org_id))
    if scene is None:
        raise HTTPException(404, "No such scene.")
    try:
        retry_scene(scene_id, org_id, prompt=prompt or None, actor_id=user["id"])
    except HTTPException as exc:
        return RedirectResponse(
            f"/admin/veo/{scene['scene_pack_id']}?error={_qs(exc.detail)}", status_code=303)
    return RedirectResponse(
        f"/admin/veo/{scene['scene_pack_id']}?msg={_qs('Scene re-queued.')}", status_code=303)


@router.post("/admin/veo/scene/{scene_id}/cancel")
def cancel_scene_route(scene_id: int, user=Depends(require_editor)):
    org_id = require_org()
    scene = one("SELECT scene_pack_id FROM veo_scenes WHERE id = %s AND org_id = %s",
                (scene_id, org_id))
    if scene is None:
        raise HTTPException(404, "No such scene.")
    try:
        cancel_scene(scene_id, org_id, actor_id=user["id"])
    except HTTPException as exc:
        return RedirectResponse(
            f"/admin/veo/{scene['scene_pack_id']}?error={_qs(exc.detail)}", status_code=303)
    return RedirectResponse(
        f"/admin/veo/{scene['scene_pack_id']}?msg={_qs('Scene cancelled.')}", status_code=303)


@router.post("/admin/veo/{pack_id}/budget")
def set_budget_route(pack_id: int, user=Depends(require_admin), budget_usd: str = Form("")):
    """Raising a spending ceiling is an admin decision, not an editor one."""
    org_id = require_org()
    pack = get_pack(pack_id, org_id)
    if pack is None:
        raise HTTPException(404, "No such scene pack.")
    value = None
    if (budget_usd or "").strip():
        try:
            value = max(0.0, float(budget_usd))
        except ValueError:
            return RedirectResponse(
                f"/admin/veo/{pack_id}?error={_qs('That budget is not a number.')}",
                status_code=303)
    q("UPDATE veo_scene_packs SET budget_usd = %s WHERE id = %s AND org_id = %s",
      (value, pack_id, org_id))
    audit("veo_budget_set", f"pack #{pack_id}",
          "cleared" if value is None else f"${value:.2f}")
    return RedirectResponse(f"/admin/veo/{pack_id}?msg={_qs('Budget updated.')}",
                            status_code=303)


def _qs(text) -> str:
    from urllib.parse import quote

    return quote(str(text)[:300])


def _flash(msg: str, error: str) -> str:
    out = ""
    if msg:
        out += f'<div class="card" style="border-color:#2a6">{esc(msg)}</div>'
    if error:
        out += f'<div class="card" style="border-color:#a33">{esc(error)}</div>'
    return out
