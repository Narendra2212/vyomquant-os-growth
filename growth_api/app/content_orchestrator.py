"""One production run: a brief, its sources, and every output it asked for.

Content Studio's single creation path. Before this module there were four, and which one ran was
decided by the format and by whether a destination happened to be ticked:
`autopilot.run_once` for destination-bound text and carousels, `common.save_draft` in a loop for
articles and unconnected channels, `video.create_project` for video, and a raw
`ThreadPoolExecutor` in `pipeline.start_copy_drafts` for copy drafts. Each wrote to a different
table, returned a different shape, and left nothing tying the results of one click together, so
there was no way to show progress, survive a partial failure, retry the one output that broke, or
answer "what did this story produce?".

What this module adds is identity, not generation. Every generator it calls is the existing one,
unchanged:

  format=text/carousel with a destination -> autopilot.run_once (one one-off plan per output)
  format=text/article without a destination -> llm + common.save_draft
  format=video                              -> video.create_project

What it owns is the `content_runs` / `content_run_outputs` / `content_run_sources` rows from
migration 044, one durable job per output, and the reconciliation that turns the artefact's own
state back into the output's state. The artefact stays in its own table, owned by the module that
knows how to review and publish it.

Source resolution is pluggable (`_SOURCE_RESOLVERS`) so Content Studio is not a crypto-news
surface: a typed topic, an evergreen pillar and a product announcement all reach the same run.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from . import brand_promotion, jobs, llm
from .auth import ROLE_RANK, audit
from .db import one, q

log = logging.getLogger(__name__)

#: Where a brief can come from. Mirrors the CHECK constraint on `content_runs.source_type`.
SOURCE_TYPES: tuple[str, ...] = ("manual", "crypto_news", "evergreen", "product", "educational",
                                 "autopilot")

#: What can be produced. Mirrors the CHECK on `content_run_outputs.format`. 'text', 'carousel' and
#: 'video' are `autopilot.FORMAT_KIND`; 'article' is the long-form draft path.
FORMATS: tuple[str, ...] = ("text", "article", "carousel", "video")

#: Formats that can be bound to a destination and so go through autopilot (`FORMAT_KIND`).
#: 'article' is always a draft for review; it has no posting route of its own.
DESTINATION_FORMATS: frozenset[str] = frozenset({"text", "carousel", "video"})

#: The editable brief. Stored in `content_runs.editorial_brief`; never overwrites the immutable
#: `content_run_sources.evidence_snapshot`.
BRIEF_FIELDS: tuple[str, ...] = ("audience", "main_message", "tone", "length", "call_to_action",
                                 "instructions")

#: An output that has reached one of these has nothing left to generate, so a retry must refuse.
SETTLED: frozenset[str] = frozenset({"generated", "needs_review", "approved", "published"})

#: States an output can be retried from. 'brand_blocked' is retryable because regenerating is
#: exactly the repair: the copy exists but its mandatory promotion could not be verified.
RETRYABLE: frozenset[str] = frozenset({"failed", "compliance_blocked", "brand_blocked"})

_MAX_OUTPUTS_PER_RUN = 24
_MAX_BRIEF_CHARS = 4000


class RunError(ValueError):
    """An operator-facing refusal. The message is safe to render."""


# =============================================================================================
# Source resolution
# =============================================================================================

def _resolve_manual(org_id: int, source_id: int | None, topic: str) -> dict[str, Any]:
    return {"topic": topic, "angle": "", "brief": {}, "sources": [], "direction": ""}


def _resolve_crypto_news(org_id: int, source_id: int | None, topic: str) -> dict[str, Any]:
    """Load a story, verify it belongs to this organisation, and snapshot its evidence.

    Imported lazily: `crypto_news.content_bridge` delegates back into this module, and Crypto News
    must stay usable when Content Studio is not, so a failure here is a refusal rather than an
    import-time dependency.
    """
    from .crypto_news import clustering, content_bridge

    if not source_id:
        raise RunError("Choose a news story.")
    story = clustering.get_story_basic(int(source_id), org_id)
    if story is None:
        # Same message whether the story does not exist or belongs to another organisation, so
        # the response cannot be used to probe for other tenants' ids.
        raise RunError(f"Story #{int(source_id)} was not found.")
    try:
        content_bridge.check_creation_gate(story, target="content")
    except ValueError as exc:
        # The gate's refusals are already operator-facing. Re-raised as `RunError` so every
        # caller of this module has one exception type to catch for "this cannot run".
        raise RunError(str(exc)) from exc

    prov = clustering.story_provenance(int(source_id), org_id)
    evidence = content_bridge.build_evidence_package(story, prov)
    first = evidence["sources"][0] if evidence["sources"] else {}
    return {
        "topic": topic or evidence["headline"][:280],
        "angle": "educational",
        # Read from the story, and used to decide both the product hook and whether promotion is
        # mandatory. Taken from the database row, never from the request.
        "category": str(story.get("category") or ""),
        "event_type": str(story.get("event_type") or ""),
        "trend_label": str(story.get("trend_label") or ""),
        "brief": {
            "audience": "Systematic and algorithmic crypto traders",
            "main_message": evidence["summary"][:600],
            "tone": "Factual, attributed, no hype",
            "call_to_action": "",
            "instructions": "",
        },
        "direction": content_bridge.evidence_as_direction(evidence),
        "sources": [{
            "source_type": "crypto_news",
            "source_id": int(source_id),
            "source_title": evidence["headline"],
            "source_url": first.get("url", ""),
            "publisher": first.get("publisher", ""),
            "evidence_snapshot": evidence,
        }],
    }


def _resolve_pillar(kind: str) -> Callable[[int, int | None, str], dict[str, Any]]:
    """Evergreen, product and educational briefs are a topic plus a standing instruction."""
    note = {
        "evergreen": "Evergreen explainer. No time-sensitive claims, no prices, no predictions.",
        "product": "VyomQuant product announcement. Only features that exist today.",
        "educational": "Teach one idea end to end with a worked example. No financial advice.",
    }[kind]

    def resolve(org_id: int, source_id: int | None, topic: str) -> dict[str, Any]:
        return {"topic": topic, "angle": "educational", "brief": {"instructions": note},
                "sources": [], "direction": note}

    return resolve


_SOURCE_RESOLVERS: dict[str, Callable[[int, int | None, str], dict[str, Any]]] = {
    "manual": _resolve_manual,
    "autopilot": _resolve_manual,
    "crypto_news": _resolve_crypto_news,
    "evergreen": _resolve_pillar("evergreen"),
    "product": _resolve_pillar("product"),
    "educational": _resolve_pillar("educational"),
}


def resolve_source(org_id: int, source_type: str, source_id: int | None = None,
                   topic: str = "") -> dict[str, Any]:
    """Prefill a brief from a source. Raises `RunError` for anything this org may not use."""
    if source_type not in SOURCE_TYPES:
        raise RunError("Unknown content source.")
    return _SOURCE_RESOLVERS[source_type](org_id, source_id, (topic or "").strip())


# =============================================================================================
# Creating a run
# =============================================================================================

def _check_can_generate(user: dict[str, Any]) -> None:
    """The floor for producing content: an editor.

    Deliberately the *lower* of the two surfaces that reach this module, not the higher. The
    Create page declares `require_admin` and the Crypto News API declares `require_editor`; each
    keeps its own rule, and this check only stops a viewer, so neither surface's permissions
    change. Tightening it here would quietly take generation away from editors, who have it
    today.
    """
    if ROLE_RANK.get(str(user.get("role") or ""), 0) < ROLE_RANK["editor"]:
        raise RunError("Generating content needs at least an editor's role.")


def _clean_brief(brief: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in BRIEF_FIELDS:
        value = str((brief or {}).get(key) or "").strip()
        if value:
            out[key] = value[:_MAX_BRIEF_CHARS]
    return out


def _brief_as_direction(brief: dict[str, Any], base: str = "") -> str:
    """Render the brief as instruction text for the generators, after any source evidence.

    The source's evidence goes first and is labelled as context rather than instruction; the
    brief follows as what the operator actually asked for.
    """
    labels = {"audience": "Audience", "main_message": "Main message", "tone": "Tone",
              "length": "Desired length", "call_to_action": "Call to action",
              "instructions": "Additional instructions"}
    lines = [f"{labels[k]}: {brief[k]}" for k in BRIEF_FIELDS if brief.get(k)]
    block = ("EDITORIAL BRIEF:\n" + "\n".join(lines)) if lines else ""
    return "\n\n".join(p for p in (base, block) if p)[:8000]


def _plan_slots(formats: list[str], channels: list[str], destinations: list[dict[str, Any]],
                ) -> list[dict[str, Any]]:
    """Expand the request into output slots.

    A slot is the unit of work, of state and of retry. The grouping deliberately follows what the
    existing generators treat as one piece of work, because the slot has to line up with one
    review decision:

      text/carousel with destinations -> ONE slot for the format, covering every destination.
          This is what an autopilot plan already is: one plan, many destinations, one
          `social_content_items` row, one approval. Splitting it per destination would create
          three items and three approvals where the product gives one.
      a draft-only channel            -> one slot per channel, because each is its own draft row
          and its own review decision.
      article                         -> one slot.
      video                           -> one slot, which becomes one `video_projects` row.
    """
    slots: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(fmt: str, channel: str) -> None:
        if (fmt, channel) in seen:
            return
        seen.add((fmt, channel))
        slots.append({"format": fmt, "channel": channel, "destination_id": None})

    for fmt in formats:
        if fmt == "article":
            add("article", "blog")
        elif fmt == "video":
            # Always one slot. With destinations it goes through autopilot, which creates the
            # project *and* files it to those destinations; without, straight to
            # `video.create_project`, which is the path a news story takes.
            add("video", "")
        else:
            if destinations:
                add(fmt, "")
            # Channels with no connected destination become review-only copy drafts, which is
            # what the Create stage's "also write drafts for platforms not connected yet" does.
            if fmt == "text":
                for ch in channels:
                    add("text", ch)
    return slots


def create_content_run(*, org_id: int, user: dict[str, Any], source_type: str = "manual",
                       source_id: int | None = None, topic: str = "", angle: str = "educational",
                       formats: list[str] | None = None,
                       destination_ids: list[int] | None = None,
                       channels: list[str] | None = None,
                       brief: dict[str, Any] | None = None,
                       video_settings: dict[str, Any] | None = None,
                       auto_approve: bool = False) -> dict[str, Any]:
    """Create one run, its source snapshots and its output slots, then queue one job per slot.

    Everything is persisted before anything is enqueued (Part 12): a job that starts immediately
    must find its output row already there. Raises `RunError` with an operator-facing message.
    """
    from . import social

    _check_can_generate(user)
    formats = [f for f in dict.fromkeys(formats or []) if f in FORMATS]
    if not formats:
        raise RunError("Choose at least one thing to make.")

    resolved = resolve_source(org_id, source_type, source_id, topic)
    topic = (topic or resolved["topic"] or "").strip()[:500]
    angle = angle if angle in llm.ANGLES else (resolved.get("angle") or "educational")
    if angle not in llm.ANGLES:
        angle = "educational"

    merged_brief = {**_clean_brief(resolved.get("brief")), **_clean_brief(brief)}
    direction = _brief_as_direction(merged_brief, resolved.get("direction") or "")

    # Mandatory VyomQuant promotion, decided once for the whole run from the source and the
    # story's trend label, and recorded on the run so no later path can quietly drop it.
    brand_required = brand_promotion.required_for(source_type,
                                                  str(resolved.get("trend_label") or ""))
    if brand_required:
        direction = (direction + "\n\n" + brand_promotion.instruction_for(
            "text", category=str(resolved.get("category") or ""),
            event_type=str(resolved.get("event_type") or ""))).strip()[:8000]

    # Destinations are re-read from the database for this organisation; the ids the browser sent
    # are only used to filter that list, never trusted as a source of truth (Part 13).
    wanted = {int(v) for v in (destination_ids or [])}
    destinations = [d for d in social.list_destinations(org_id)
                    if d["id"] in wanted
                    and d["status"] in social.PUBLISHABLE_STATUS] if wanted else []

    channels = [c for c in dict.fromkeys(channels or []) if c in llm.PLATFORM_SPECS]
    slots = _plan_slots(formats, channels, destinations)
    if not slots:
        raise RunError("Nothing to make: choose a destination, a platform to draft for, "
                       "an article or a video.")
    if len(slots) > _MAX_OUTPUTS_PER_RUN:
        raise RunError(f"That is {len(slots)} outputs in one run; the limit is "
                       f"{_MAX_OUTPUTS_PER_RUN}. Split the request.")

    run = one("""INSERT INTO content_runs (org_id, created_by, source_type, source_id, topic,
                                           angle, editorial_brief, status, requested_outputs,
                                           brand_required, brand_policy_version)
                 VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,'queued',%s,%s,%s) RETURNING *""",
              (org_id, user["id"], source_type, source_id, topic, angle,
               json.dumps({**merged_brief, "direction": direction,
                           "video": _clean_video_settings(video_settings),
                           "destination_ids": [int(d["id"]) for d in destinations],
                           "destination_names": [f"{d['platform']} · {d['destination_name']}"
                                                 for d in destinations],
                           "category": str(resolved.get("category") or ""),
                           "event_type": str(resolved.get("event_type") or ""),
                           "trend_label": str(resolved.get("trend_label") or ""),
                           "auto_approve": bool(auto_approve)}), len(slots),
               brand_required,
               brand_promotion.POLICY_VERSION if brand_required else ""))

    for src in resolved.get("sources") or []:
        q("""INSERT INTO content_run_sources (org_id, run_id, source_type, source_id,
                                              source_title, source_url, publisher,
                                              evidence_snapshot)
             VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
          (org_id, run["id"], src["source_type"], src.get("source_id"),
           str(src.get("source_title") or "")[:500], str(src.get("source_url") or "")[:1000],
           str(src.get("publisher") or "")[:200],
           json.dumps(src.get("evidence_snapshot") or {})))

    created = []
    for slot in slots:
        row = one("""INSERT INTO content_run_outputs (org_id, run_id, format, channel,
                                                      destination_id, status, brand_required)
                     VALUES (%s,%s,%s,%s,%s,'pending',%s)
                     ON CONFLICT ON CONSTRAINT content_run_outputs_slot DO NOTHING
                     RETURNING *""",
                  (org_id, run["id"], slot["format"], slot["channel"], slot["destination_id"],
                   brand_required))
        if row is not None:
            created.append(row)

    for row in created:
        if _starts_fast(row):
            # `autopilot.run_once` and `video.create_project` only insert a row and enqueue the
            # real work, so starting them in the request costs no model call and lets the page
            # report immediately that the pipeline is moving. The slow outputs -- the ones that
            # call the model to write copy -- are queued, which is the defect this fixes: the
            # old news path made up to ten sequential model calls inside one HTTP request.
            _run_output_now(run, row)
            continue
        job = jobs.enqueue(
            "content_output_generate",
            {"run_id": run["id"], "output_id": row["id"]},
            org_id=org_id,
            # Keyed on the output row, which is already unique per (run, format, channel,
            # destination). A double-clicked form therefore cannot produce a second job, while two
            # deliberately different requests get different runs and so different keys -- the
            # failure of the old `crypto_news:content:{org}:{story}:{format}` key, which swallowed
            # every later request for the same story and format forever.
            idempotency_key=f"content_run:{run['id']}:output:{row['id']}",
            max_attempts=3,
        )
        q("UPDATE content_run_outputs SET job_id = %s, updated_at = now() WHERE id = %s",
          (job["id"], row["id"]))

    audit("content_run_create", f"run #{run['id']}",
          f"{source_type}" + (f" #{source_id}" if source_id else "")
          + f"; {len(created)} output(s): " + ", ".join(
              f"{s['format']}/{s['channel'] or '-'}" for s in slots), user=user)
    _recount(run["id"])
    return run_detail(run["id"], org_id) or {"run": run, "outputs": [], "sources": []}


def _starts_fast(output: dict[str, Any]) -> bool:
    """True when starting this output is a row insert plus an enqueue, with no model call.

    Every slot without a channel is either `autopilot.run_once` or `video.create_project`, and
    both only persist a row and queue the real work. Every slot *with* a channel writes copy, so
    it calls the model and must be queued.
    """
    return not output["channel"]


def _run_output_now(run: dict[str, Any], output: dict[str, Any]) -> None:
    """Start one fast output in the caller's thread, recording its failure like the job would."""
    try:
        content_output_generate_job({"payload": {"run_id": run["id"], "output_id": output["id"]}})
    except Exception as exc:  # noqa: BLE001 - one output's failure must not fail the run
        log.exception("content run %s output %s failed to start", run["id"], output["id"])
        _mark(int(output["id"]), "failed", error=str(exc))


def _clean_video_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    s = settings or {}
    out = {
        "pillar": str(s.get("pillar") or "educational"),
        "length": str(s.get("length") or ""),
        "voice": str(s.get("voice") or ""),
        "theme": str(s.get("theme") or ""),
        "ai_style": str(s.get("ai_style") or ""),
        "approve_script": bool(s.get("approve_script", True)),
    }
    if out["length"] not in ("", "short", "standard", "long"):
        out["length"] = ""
    return out


# =============================================================================================
# Generating one output
# =============================================================================================

def _run_of(output: dict[str, Any]) -> dict[str, Any] | None:
    return one("SELECT * FROM content_runs WHERE id = %s AND org_id = %s",
               (output["run_id"], output["org_id"]))


def _mark(output_id: int, status: str, *, error: str = "",
          asset_type: str | None = None, asset_id: int | None = None) -> None:
    # An empty `error` keeps whatever is already there rather than clearing it: the brand
    # validator writes its reason before the status is set, and the two must not race. The job
    # start and `retry_output` both clear it explicitly, which is where clearing belongs.
    q("""UPDATE content_run_outputs
            SET status = %s,
                error_message = CASE WHEN %s = '' THEN error_message ELSE %s END,
                generated_asset_type = COALESCE(%s, generated_asset_type),
                generated_asset_id = COALESCE(%s, generated_asset_id),
                updated_at = now()
          WHERE id = %s""",
      (status, error[:2000], error[:2000], asset_type, asset_id, output_id))


def _recount(run_id: int) -> dict[str, Any] | None:
    """Recompute the run's counters and status from its outputs.

    Recomputed rather than incremented, so the summary cannot drift permanently away from the
    rows it summarises. A run is 'partial' when it has both a settled output and a failure, which
    is the state Part 7 requires: one failure must not discard four successes.
    """
    return one("""
        WITH tally AS (
            SELECT count(*) FILTER (WHERE status IN ('generated','needs_review','approved',
                                                     'published')) AS done,
                   count(*) FILTER (WHERE status IN ('failed','compliance_blocked',
                                                     'brand_blocked')) AS bad,
                   count(*) FILTER (WHERE status IN ('pending','generating')) AS busy
              FROM content_run_outputs WHERE run_id = %s
        )
        UPDATE content_runs r
           SET completed_outputs = t.done,
               failed_outputs    = t.bad,
               status = CASE
                          WHEN r.status = 'cancelled' THEN 'cancelled'
                          WHEN t.busy > 0 AND (t.done > 0 OR t.bad > 0) THEN 'running'
                          WHEN t.busy > 0 THEN 'queued'
                          WHEN t.bad > 0 AND t.done > 0 THEN 'partial'
                          WHEN t.bad > 0 THEN 'failed'
                          ELSE 'completed'
                        END,
               completed_at = CASE WHEN t.busy = 0 THEN COALESCE(r.completed_at, now()) END,
               updated_at = now()
          FROM tally t
         WHERE r.id = %s
     RETURNING r.*""", (run_id, run_id))


def _direction_for(run: dict[str, Any]) -> str:
    return str((run.get("editorial_brief") or {}).get("direction") or "")


def _generate_draft(run: dict[str, Any], output: dict[str, Any]) -> tuple[str, int]:
    """Write one channel's copy and store it as a `drafts` row (compliance runs inside)."""
    from .common import save_draft

    channel = output["channel"] or "blog"
    topic = run["topic"] or ""
    direction = _direction_for(run)
    title, body = topic[:240], ""
    try:
        if output["format"] == "article" or channel == "blog":
            out = llm.complete_json(
                "Write an educational, compliance-safe article grounded only in the context "
                f"below.\n\n{topic}\n\n{direction}\n\nJSON keys: title, body (markdown).",
                channel="blog", task="text")
        else:
            out = llm.draft_content(f"{topic}\n\n{direction}", channel, run["angle"])
        title = str(out.get("title") or topic)[:240]
        body = str(out.get("body") or "").strip()
    except Exception as exc:  # noqa: BLE001 - the model is optional; fall back to the evidence
        log.warning("content run %s output %s: model failed (%s); using the brief verbatim",
                    run["id"], output["id"], exc)
        body = _fallback_body(run, channel)
    if not body:
        body = _fallback_body(run, channel)

    # Mandatory promotion, applied here rather than trusted to the prompt. `ensure` returns copy
    # that carries it whatever the model did -- including the deterministic fallback above, which
    # never saw an instruction at all (11.9).
    promo = None
    if output["brand_required"]:
        brief = run.get("editorial_brief") or {}
        body, promo = brand_promotion.ensure(
            body, output["format"], channel,
            category=str(brief.get("category") or ""),
            event_type=str(brief.get("event_type") or ""))

    row = save_draft("content", channel, title, body, auto=False,
                     org_id=run["org_id"], content_run_id=run["id"])
    # 'rejected' is the compliance gate refusing the copy, which is a reviewable outcome, not a
    # generation failure: the draft exists and an editor can rewrite it.
    if row["status"] == "rejected":
        return "compliance_blocked", int(row["id"])

    if output["brand_required"]:
        # Re-read the stored body: `compliance.check` may have rewritten it (it appends the ASCI
        # disclaimer, and can return `fixed_text`), so the promotion must be verified against what
        # was actually saved, not against what was sent.
        stored = one("SELECT body FROM drafts WHERE id = %s", (int(row["id"]),)) or {}
        check = brand_promotion.validate(str(stored.get("body") or body),
                                        fmt=output["format"], channel=channel)
        _record_brand(int(output["id"]), check, promo)
        if not check.ok:
            return "brand_blocked", int(row["id"])
    return "needs_review", int(row["id"])


def _record_brand(output_id: int, check: Any, promo: Any) -> None:
    """Store what the brand engine used and what the validator found.

    A failed check also writes `error_message`, so an operator sees *why* an output is brand
    blocked in the run panel without opening the JSON.
    """
    q("""UPDATE content_run_outputs
            SET brand_check = %s::jsonb,
                brand_policy_version = %s,
                brand_cta_key = %s,
                brand_cta_url = %s,
                brand_claim = %s,
                brand_placement = %s,
                error_message = CASE WHEN %s THEN error_message ELSE %s END,
                updated_at = now()
          WHERE id = %s""",
      (json.dumps(check.as_dict()), brand_promotion.POLICY_VERSION,
       str(getattr(promo, "cta_key", "") or ""), str(getattr(promo, "cta_url", "") or ""),
       str(getattr(promo, "claim", "") or ""), str(getattr(promo, "placement", "") or ""),
       bool(check.ok), f"Brand promotion incomplete: {check.reason}"[:2000],
       output_id))


def _fallback_body(run: dict[str, Any], channel: str) -> str:
    """Deterministic attributed copy when no model is configured.

    Built from the run's own evidence snapshot, so it is still attributed and still carries the
    verification caveat; it never invents a fact the sources do not contain.
    """
    src = one("""SELECT source_title, source_url, publisher, evidence_snapshot
                   FROM content_run_sources WHERE run_id = %s ORDER BY id LIMIT 1""",
              (run["id"],))
    brief = run.get("editorial_brief") or {}
    if src is None:
        return "\n\n".join(p for p in (run["topic"], brief.get("main_message") or "",
                                       brief.get("instructions") or "") if p) or run["topic"]
    ev = src.get("evidence_snapshot") or {}
    status = ev.get("verification_status") or "unverified"
    note = ("" if status == "verified" else
            f"\n\nNote: this story is marked '{status}' and needs editorial verification "
            f"before publishing.")
    tail = f"\n\nSource: {src['source_url']}" if src["source_url"] else ""
    body = (f"{src['source_title']}\n\n"
            f"According to {src['publisher'] or 'industry reports'}: "
            f"{ev.get('summary') or brief.get('main_message') or ''}{tail}{note}")
    if channel == "x" and len(body) > 260:
        body = f"{src['source_title'][:160]} (via {src['publisher'] or 'reports'}). " \
               f"{src['source_url']}".strip()
    return body


def _generate_destination_post(run: dict[str, Any],
                               output: dict[str, Any]) -> tuple[str, int | None]:
    """Hand every chosen destination for this format to the existing autopilot path, unchanged.

    One `run_once` call covering all of them, not one per destination: a one-off plan with many
    destinations producing a single `social_content_items` row is exactly what autopilot already
    is, and it is one approval for the reviewer. Splitting it would multiply both the plans and
    the review decisions.
    """
    from . import autopilot

    brief = run.get("editorial_brief") or {}
    cfg = brief.get("video") or {}
    dest_ids = [int(d) for d in (brief.get("destination_ids") or [])]
    if not dest_ids:
        raise RunError("No destination is connected for this format any more.")
    plan = autopilot.run_once(
        org_id=run["org_id"],
        user={"id": run["created_by"], "role": "admin"},
        fmt=output["format"],
        destination_ids=dest_ids,
        topic=run["topic"],
        angle=run["angle"],
        # The human approval gate is never bypassed from Content Studio. `auto_approve` on the
        # run records what the operator asked for; releasing it stays with the Review stage.
        auto_approve=False,
        approve_script=bool(cfg.get("approve_script", True)),
        length=str(cfg.get("length") or ""),
        look=str(cfg.get("theme") or ""),
        voice=str(cfg.get("voice") or ""),
        ai_style=str(cfg.get("ai_style") or ""),
        direction=_direction_for(run),
    )
    # `run_once` returns the plan row, but a caller that has substituted its own generator may
    # return anything. Without an id the output is still correctly 'generating' -- it just has no
    # artefact for `reconcile_run` to follow, which is the right outcome for a stand-in.
    plan_id = plan.get("id") if isinstance(plan, dict) else None
    return "generating", (int(plan_id) if plan_id else None)


def _generate_video(run: dict[str, Any], output: dict[str, Any]) -> tuple[str, int]:
    """Start the existing video pipeline. No stage is added, removed or reordered."""
    from . import video

    brief = run.get("editorial_brief") or {}
    cfg = brief.get("video") or {}
    src = one("""SELECT source_type, source_id, source_title, source_url, publisher,
                        evidence_snapshot
                   FROM content_run_sources WHERE run_id = %s ORDER BY id LIMIT 1""",
              (run["id"],))
    # Everything Part 10 requires the project to carry, in the artefacts the stages already read.
    extra: dict[str, Any] = {"content_run_id": run["id"]}
    if src is not None:
        extra["crypto_news"] = src.get("evidence_snapshot") or {}
        extra["source"] = {"type": src["source_type"], "id": src["source_id"],
                           "title": src["source_title"], "url": src["source_url"],
                           "publisher": src["publisher"]}

    direction = _direction_for(run)
    if output["brand_required"]:
        # The script stage reads `artefacts["brand_promotion"]["narration_line"]` and must place
        # that exact sentence in the narration; the SEO stage appends the description block. The
        # brief is stored on the project so every stage sees the same approved wording, and so the
        # validator can check the rendered result against it later.
        promo = brand_promotion.video_brief(
            length_key=str(cfg.get("length") or "standard"),
            category=str(brief.get("category") or ""),
            event_type=str(brief.get("event_type") or ""))
        extra["brand_promotion"] = promo.as_dict()
        direction = (direction + "\n\n" + brand_promotion.instruction_for(
            "video", category=str(brief.get("category") or ""))
            + f"\nSay this line verbatim in the narration: \"{promo.extras['narration_line']}\""
        ).strip()[:8000]

    project = video.create_project(
        org_id=run["org_id"],
        topic=(run["topic"] or "")[:300],
        pillar=str(cfg.get("pillar") or "educational"),
        created_by=run["created_by"],
        direction=direction,
        approve_script=bool(cfg.get("approve_script", True)),
        length=str(cfg.get("length") or ""),
        voice=str(cfg.get("voice") or ""),
        theme=str(cfg.get("theme") or ""),
        ai_style=str(cfg.get("ai_style") or ""),
        extra_artefacts=extra,
    )
    q("UPDATE video_projects SET content_run_id = %s WHERE id = %s", (run["id"], project["id"]))
    if output["brand_required"]:
        _record_brand(int(output["id"]), brand_promotion.BrandCheck(
            ok=False, missing=("the video has not reached its review stage yet",)), promo)
    return "generating", int(project["id"])


@jobs.handler("content_output_generate")
def content_output_generate_job(job: dict) -> dict[str, Any]:
    """Produce exactly one output. A failure here fails this output and no other."""
    payload = job.get("payload") or {}
    output_id = int(payload.get("output_id") or 0)
    output = one("SELECT * FROM content_run_outputs WHERE id = %s", (output_id,))
    if output is None:
        return {"skipped": "output row is gone"}
    if output["status"] not in ("pending", "failed"):
        return {"skipped": f"output #{output_id} is {output['status']}"}
    run = _run_of(output)
    if run is None:
        _mark(output_id, "failed", error="The production run is gone.")
        return {"skipped": "run is gone"}
    if run["status"] == "cancelled":
        _mark(output_id, "cancelled")
        return {"skipped": "run cancelled"}

    q("UPDATE content_run_outputs SET status = 'generating', attempts = attempts + 1, "
      "error_message = NULL, updated_at = now() WHERE id = %s", (output_id,))
    has_dests = bool((run.get("editorial_brief") or {}).get("destination_ids"))
    try:
        if output["channel"]:
            # A named channel is always its own draft for review (an article, or a platform with
            # no connected destination).
            status, asset_id = _generate_draft(run, output)
            asset_type = "draft"
        elif has_dests:
            status, asset_id = _generate_destination_post(run, output)
            asset_type = "autopilot_plan"
        elif output["format"] == "video":
            status, asset_id = _generate_video(run, output)
            asset_type = "video_project"
        else:
            raise RunError("No destination is connected for this format any more.")
    except Exception as exc:  # noqa: BLE001 - one output's failure is recorded, not propagated
        log.exception("content run %s output %s failed", run["id"], output_id)
        _mark(output_id, "failed", error=str(exc))
        _recount(run["id"])
        # Returning rather than re-raising: `jobs.fail` would retry the whole job, but the output
        # already carries the error and Content Studio offers an explicit retry.
        return {"failed": str(exc)[:300], "output_id": output_id}

    _mark(output_id, status, asset_type=asset_type, asset_id=asset_id)
    _recount(run["id"])
    return {"output_id": output_id, "status": status, "asset_type": asset_type,
            "asset_id": asset_id}


# =============================================================================================
# Reconciliation: the artefact's own state becomes the output's state
# =============================================================================================

def reconcile_run(run_id: int) -> int:
    """Move 'generating' outputs forward by reading the artefact they created.

    The generators are asynchronous in their own right -- autopilot queues its plan job, the video
    pipeline walks nine stages -- so an output is only 'generating' until its artefact reports
    something. Reading the artefact table is what keeps Content Studio from claiming completion
    just because a job was queued.
    """
    moved = 0
    for output in q("""SELECT * FROM content_run_outputs
                        WHERE run_id = %s AND status = 'generating'
                          AND generated_asset_id IS NOT NULL""", (run_id,)):
        kind = output["generated_asset_type"]
        if kind == "autopilot_plan":
            moved += _reconcile_plan(output)
        elif kind == "video_project":
            moved += _reconcile_video(output)
        elif kind == "draft":
            moved += _reconcile_draft(output)
    if moved:
        _recount(run_id)
    return moved


def _reconcile_plan(output: dict[str, Any]) -> int:
    run_row = one("""SELECT status, detail, item_id FROM autopilot_runs
                      WHERE plan_id = %s AND org_id = %s
                      ORDER BY created_at DESC LIMIT 1""",
                  (output["generated_asset_id"], output["org_id"]))
    if run_row is None:
        return 0
    if run_row["status"] == "failed":
        _mark(output["id"], "failed", error=str(run_row["detail"] or "")[:2000])
        return 1
    if run_row["status"] == "skipped":
        _mark(output["id"], "failed",
              error=str(run_row["detail"] or "The destination could not be used.")[:2000])
        return 1
    if not run_row["item_id"]:
        return 0
    # The item is the reviewable artefact; re-point the output at it so the Review inbox and this
    # run agree on what was produced.
    q("UPDATE social_content_items SET content_run_id = (SELECT run_id FROM content_run_outputs "
      "WHERE id = %s) WHERE id = %s AND org_id = %s",
      (output["id"], run_row["item_id"], output["org_id"]))
    item = one("SELECT status FROM social_content_items WHERE id = %s AND org_id = %s",
               (run_row["item_id"], output["org_id"]))
    status = {"published": "published", "approved": "approved", "scheduled": "approved"}.get(
        str((item or {}).get("status") or ""), "needs_review")
    _mark(output["id"], status, asset_type="content_item", asset_id=int(run_row["item_id"]))
    return 1


def _reconcile_video(output: dict[str, Any]) -> int:
    project = one("SELECT stage, status, last_error, artefacts FROM video_projects "
                  "WHERE id = %s AND org_id = %s",
                  (output["generated_asset_id"], output["org_id"]))
    if project is None:
        return 0
    if project["status"] == "failed":
        _mark(output["id"], "failed", error=str(project["last_error"] or "")[:2000])
        return 1
    if project["status"] == "blocked":
        _mark(output["id"], "compliance_blocked",
              error=str(project["last_error"] or "The compliance stage blocked this video.")[:2000])
        return 1
    if project["status"] in ("awaiting_review", "ready") or project["stage"] in ("review", "done"):
        if output["brand_required"]:
            # Checked against what the stages actually produced -- narration, subtitles,
            # description, overlays -- not against the brief they were given. A brand name living
            # only in the script JSON is explicitly not enough (Part 10).
            check = brand_promotion.validate_video(project.get("artefacts") or {})
            _record_brand(int(output["id"]), check, None)
            if not check.ok:
                _mark(output["id"], "brand_blocked", error=check.reason[:2000])
                return 1
        _mark(output["id"], "needs_review")
        return 1
    return 0


def _reconcile_draft(output: dict[str, Any]) -> int:
    draft = one("SELECT status FROM drafts WHERE id = %s", (output["generated_asset_id"],))
    if draft is None:
        return 0
    status = {"approved": "approved", "auto_approved": "approved", "sent": "published",
              "rejected": "compliance_blocked"}.get(str(draft["status"]), "needs_review")
    _mark(output["id"], status)
    return 1


def sweep() -> int:
    """Reconcile every open run. Cheap, idempotent, called from `jobs.tick()`."""
    moved = 0
    for row in q("""SELECT id FROM content_runs
                     WHERE status IN ('queued', 'running', 'partial')
                       AND updated_at > now() - interval '7 days'
                     ORDER BY id LIMIT 200"""):
        try:
            moved += reconcile_run(int(row["id"]))
        except Exception:  # noqa: BLE001 - one run must not stop the sweep
            log.exception("reconciling content run %s failed", row["id"])
    return moved


# =============================================================================================
# Reads and retries
# =============================================================================================

def run_detail(run_id: int, org_id: int) -> dict[str, Any] | None:
    """A run with its outputs and sources, scoped to one organisation."""
    run = one("SELECT * FROM content_runs WHERE id = %s AND org_id = %s", (run_id, org_id))
    if run is None:
        return None
    outputs = q("""SELECT o.*, d.destination_name, d.platform
                     FROM content_run_outputs o
                     LEFT JOIN social_destinations d
                            ON d.id = o.destination_id AND d.org_id = o.org_id
                    WHERE o.run_id = %s ORDER BY o.id""", (run_id,))
    sources = q("""SELECT id, source_type, source_id, source_title, source_url, publisher
                     FROM content_run_sources WHERE run_id = %s ORDER BY id""", (run_id,))
    return {"run": run, "outputs": outputs, "sources": sources}


def recent_runs(org_id: int, limit: int = 15) -> list[dict[str, Any]]:
    return q("""SELECT r.*, u.email AS creator,
                       (SELECT source_title FROM content_run_sources s
                         WHERE s.run_id = r.id ORDER BY s.id LIMIT 1) AS source_title
                  FROM content_runs r LEFT JOIN users u ON u.id = r.created_by
                 WHERE r.org_id = %s ORDER BY r.created_at DESC LIMIT %s""",
             (org_id, max(1, min(100, limit))))


def retry_output(output_id: int, org_id: int, user: dict[str, Any]) -> dict[str, Any]:
    """Re-queue one failed output. Refuses anything that already produced something."""
    _check_can_generate(user)
    output = one("SELECT * FROM content_run_outputs WHERE id = %s AND org_id = %s",
                 (output_id, org_id))
    if output is None:
        raise RunError("That output was not found.")
    if output["status"] in SETTLED:
        raise RunError(f"That output is already {output['status'].replace('_', ' ')}; "
                       f"retrying would make a second copy.")
    if output["status"] not in RETRYABLE:
        raise RunError(f"That output is {output['status'].replace('_', ' ')} and cannot be "
                       f"retried.")

    q("""UPDATE content_run_outputs
            SET status = 'pending', error_message = NULL, generated_asset_type = NULL,
                generated_asset_id = NULL, updated_at = now()
          WHERE id = %s""", (output_id,))
    job = jobs.enqueue(
        "content_output_generate",
        {"run_id": output["run_id"], "output_id": output_id},
        org_id=org_id,
        # The attempt count is part of the key so a retry is a new job rather than the previous
        # one returned from the idempotency guard.
        idempotency_key=f"content_run:{output['run_id']}:output:{output_id}:retry:"
                        f"{int(output['attempts'])}",
        max_attempts=3,
    )
    q("UPDATE content_run_outputs SET job_id = %s WHERE id = %s", (job["id"], output_id))
    audit("content_run_retry", f"output #{output_id}", f"run #{output['run_id']}", user=user)
    _recount(int(output["run_id"]))
    return job


def override_brand(output_id: int, org_id: int, user: dict[str, Any], reason: str) -> None:
    """Let a brand-blocked output through, on the record.

    11.8 allows an exception only when it is explicit and audited, so this needs an administrator
    and a reason, writes both to the row, and goes into the audit log. It never silently publishes:
    the output moves to `needs_review`, so a human still approves it.
    """
    if ROLE_RANK.get(str(user.get("role") or ""), 0) < ROLE_RANK["admin"]:
        raise RunError("Only an administrator can waive the brand-promotion requirement.")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise RunError("Give a reason of at least 10 characters for waiving the requirement.")
    output = one("SELECT * FROM content_run_outputs WHERE id = %s AND org_id = %s",
                 (output_id, org_id))
    if output is None:
        raise RunError("That output was not found.")
    if output["status"] != "brand_blocked":
        raise RunError("That output is not blocked on brand promotion.")
    q("""UPDATE content_run_outputs
            SET status = 'needs_review', brand_override_by = %s, brand_override_reason = %s,
                brand_override_at = now(), updated_at = now()
          WHERE id = %s""", (user["id"], reason[:1000], output_id))
    audit("content_run_brand_override", f"output #{output_id}",
          f"run #{output['run_id']}: {reason[:200]}", user=user)
    _recount(int(output["run_id"]))


def cancel_run(run_id: int, org_id: int, user: dict[str, Any]) -> None:
    _check_can_generate(user)
    run = one("SELECT * FROM content_runs WHERE id = %s AND org_id = %s", (run_id, org_id))
    if run is None:
        raise RunError("That run was not found.")
    q("UPDATE content_runs SET status = 'cancelled', updated_at = now() WHERE id = %s", (run_id,))
    q("""UPDATE content_run_outputs SET status = 'cancelled', updated_at = now()
          WHERE run_id = %s AND status IN ('pending', 'failed')""", (run_id,))
    audit("content_run_cancel", f"run #{run_id}", "", user=user)


def run_for_asset(asset_type: str, asset_id: int, org_id: int) -> dict[str, Any] | None:
    """The run and source behind an artefact, for the Review inbox's provenance panel."""
    return one("""SELECT r.id, r.topic, r.angle, r.source_type, r.source_id, r.editorial_brief,
                         s.source_title, s.source_url, s.publisher, s.evidence_snapshot
                    FROM content_run_outputs o
                    JOIN content_runs r ON r.id = o.run_id AND r.org_id = o.org_id
               LEFT JOIN content_run_sources s ON s.run_id = r.id
                   WHERE o.generated_asset_type = %s AND o.generated_asset_id = %s
                     AND o.org_id = %s
                ORDER BY s.id LIMIT 1""", (asset_type, asset_id, org_id))
