"""Video production pipeline: research, script, compliance, voiceover, b-roll, render, SEO.

Adapted from the RichFounder Colab notebook. The stage sequence is the notebook's and it is a
good sequence; what changed is everything that made the notebook a notebook.

**The 60-second sleeps are gone.** The notebook calls `time.sleep(60)` before each of four model
calls to stay inside a free-tier token-per-minute limit, which costs four minutes of blocked
execution whether or not the limit was near. Here each stage is a separate queued job, and
pacing is `run_after_seconds` on the next one: the process is free in between, and
`VIDEO_STAGE_PACING_SECONDS` defaults to **0** because a paid key does not need it. A real
rate-limit response is handled better than a fixed sleep ever could be -- the job fails, and
`jobs.fail` reschedules it with exponential backoff, so the wait matches the actual limit.

**A failure no longer discards paid-for output.** The notebook runs seven stages in one cell; a
failure at the render stage loses the research, the verified facts and the script, and recovering
means buying all three again. Here every stage writes into `video_projects.artefacts` before the
next is queued, and `video_projects.stage` names what runs next. Retrying resumes.

**The compliance gate is a stage, and it blocks.** This is the substantive change, not a port
detail. The notebook's prompts ask for "shocking facts with specific dollar amounts", a CPM
target and two affiliate placements -- the house style of a get-rich channel. VyomQuant is an
algorithmic crypto trading product marketed in India, where `compliance.py` and the ASCI
disclaimer rules exist for a reason, and `growth-os.md` is unambiguous: never add a profit,
return or win-rate claim anywhere, and never bypass the compliance gate. So the narration goes
through `compliance.check()` and a blocking finding stops the pipeline at `stage='compliance'`
with `status='blocked'` rather than rendering a video nobody can publish.

**MoviePy is not used.** The notebook pins `moviepy==1.0.3`, whose `moviepy.editor` module no
longer exists in 2.x, and whose `TextClip` needs ImageMagick -- the notebook installs it and
patches its policy file. Calling FFmpeg directly removes both dependencies, and on-screen text
becomes a subtitle track, which is more robust than burned-in `TextClip` timing and produces the
caption files platforms want as a side effect rather than as extra work.

**Nothing here runs on the API host.** `docs/growth-os-expansion.md` blocker B4: the production
instance is 2 GB RAM and 2 vCPU shared with PostgreSQL, n8n and Caddy. An H.264 transcode there
is an outage, not a slow request. `ffmpeg_available()` reports the truth and the render stage
fails with an explanatory message rather than pretending, so the same code is correct on a worker
host and honest on the web host.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import compliance, jobs, storage
from .db import one, q

log = logging.getLogger(__name__)

#: Artificial delay before the next stage's job becomes due. 0 by default: the notebook's
#: cool-down existed for a free-tier token limit, and a job queue with exponential backoff is
#: the correct answer to a rate limit. Set it to 60 if running on a free Anthropic key.
STAGE_PACING_SECONDS = int(os.getenv("VIDEO_STAGE_PACING_SECONDS", "0"))

#: Target geometry. Landscape for the main cut, vertical for the short.
LANDSCAPE = (1920, 1080)
VERTICAL = (1080, 1920)
FPS = int(os.getenv("VIDEO_FPS", "30"))

#: Narration speaking rate, words per minute, used to estimate subtitle timing before the audio
#: exists and to sanity-check script length. Measured from edge-tts output at the default rate;
#: it is an estimate and the subtitle builder rescales it against the real audio duration.
WORDS_PER_MINUTE = int(os.getenv("VIDEO_WORDS_PER_MINUTE", "145"))

#: Voice for edge-tts. Free and keyless, which is why the notebook chose it and why it survives
#: the port. A different locale is a configuration change, not a code change: the voice name
#: carries the language, so `en-US-GuyNeural` -> `hi-IN-MadhurNeural` is the whole edit.
TTS_VOICE = os.getenv("VIDEO_TTS_VOICE", "en-US-GuyNeural")
TTS_RATE = os.getenv("VIDEO_TTS_RATE", "+5%")

#: Which speech provider the voiceover stage uses. edge-tts by default, and that default is a
#: commitment rather than a placeholder: it is free, needs no key, and every existing project
#: was voiced with it.
VOICE_PROVIDER = os.getenv("VIDEO_VOICE_PROVIDER", "edge-tts").strip().lower() or "edge-tts"

#: Pexels supplies b-roll. Optional: without a key the render falls back to a plain background,
#: which is a worse video and not a failed one.
PEXELS_API_KEY_ENV = "PEXELS_API_KEY"

#: Longest short-form cut, in seconds. Instagram Reels and YouTube Shorts both accept more now,
#: but the cut is a hook rather than a second video and 58s keeps it inside every platform's
#: Shorts treatment.
SHORT_MAX_SECONDS = int(os.getenv("VIDEO_SHORT_MAX_SECONDS", "58"))

#: The ordered pipeline. `video_projects.stage` holds the *next* stage to run, so advancing is
#: a lookup in this tuple rather than a branch per stage.
STAGES: tuple[str, ...] = ("research", "script", "compliance", "voiceover", "broll", "render",
                           "seo", "review", "done")

#: Content pillars. Deliberately *not* the notebook's startup/trading/investing/automation set:
#: that is RichFounder's remit. These reuse the angle vocabulary `llm.ANGLES` and `studio.py`
#: already define, so a video and a text post about the same thing are the same thing, and the
#: brand brief in `llm.BRAND_BRIEF` constrains both.
PILLARS: dict[str, str] = {
    "educational": "a genuinely useful systematic-trading idea explained with a concrete example",
    "myth": "a common misconception about backtesting or algorithmic trading, corrected",
    "howto": "a step-by-step walkthrough the viewer can follow",
    "india_tax": "Indian crypto tax mechanics as they affect active traders, as general information",
    "feature": "one VyomQuant capability: the problem it solves, how it works, who it is for",
    "founder": "build-in-public: what we built, why, and what it taught us",
    "comparison": "a fair comparison of two approaches with the trade-offs stated",
}


class StageBlocked(RuntimeError):
    """A stage cannot proceed for a reason a retry will not fix: a compliance finding, a missing
    binary, an absent credential. Raised rather than returned so a handler cannot forget to
    check, and caught by `_run_stage` which records it as `blocked` instead of `failed` -- the
    distinction matters because `failed` is retried and `blocked` needs a person."""


# ---------------- capability probes ----------------

def ffmpeg_available() -> tuple[bool, str]:
    """Whether FFmpeg can be used here, and what is missing when it cannot.

    Reported rather than assumed because the same image runs on the web host, where FFmpeg is
    deliberately absent, and on the worker host, where it is required. A probe means the render
    stage's failure message can say which host it is on.
    """
    binary = shutil.which("ffmpeg")
    if not binary:
        return False, ("ffmpeg is not on PATH in this container. The render stage runs on the "
                       "media worker host, not on growth-api: see docker-compose.worker.yml.")
    if not shutil.which("ffprobe"):
        return False, "ffmpeg is present but ffprobe is not; both are needed."
    return True, binary


def edge_tts_available() -> tuple[bool, str]:
    try:
        import edge_tts  # noqa: F401
    except ImportError:
        return False, ("edge-tts is not installed in this image. It is in "
                       "growth_api/requirements-worker.txt, not the API requirements.")
    return True, "edge-tts"


def tts_available() -> tuple[bool, str]:
    """Whether the *configured* speech provider can be used on this host.

    Kept under its original name because `_voiceover` and `capabilities()` already call it and
    the question it answers has not changed -- only the number of possible answers has.
    """
    provider = voice_provider()
    if provider is None:
        known = ", ".join(sorted(VOICE_PROVIDERS)) or "none"
        return False, (f"VIDEO_VOICE_PROVIDER is {VOICE_PROVIDER!r}, which is not a registered "
                       f"speech provider. Registered: {known}.")
    ok, why = provider.available()
    return ok, (why if ok else f"{provider.name}: {why}")


def pexels_available() -> tuple[bool, str]:
    if not os.getenv(PEXELS_API_KEY_ENV, "").strip():
        return False, (f"{PEXELS_API_KEY_ENV} is empty. B-roll will fall back to a plain "
                       f"background, which still renders.")
    return True, "configured"


def capabilities() -> dict[str, tuple[bool, str]]:
    """Everything the pipeline needs, and whether this host has it. Rendered on the studio page
    so an operator sees the gap before starting a project rather than after."""
    s3_ok, s3_why = storage.s3_available()
    return {
        "ffmpeg": ffmpeg_available(),
        # Keyed on the role, not the vendor, now that the backend is configurable: an operator
        # reading "voice: unavailable" does not need to know which provider is selected to
        # understand what is broken, and the reason names it.
        "voice": tts_available(),
        "pexels": pexels_available(),
        "anthropic": (bool(os.getenv("ANTHROPIC_API_KEY", "").strip()),
                      "configured" if os.getenv("ANTHROPIC_API_KEY", "").strip()
                      else "ANTHROPIC_API_KEY is empty; every model stage will fail."),
        "storage": ((True, f"local backend at {storage.MEDIA_ROOT}")
                    if storage.backend() == "local" else (s3_ok, s3_why)),
    }


# ---------------- project state ----------------

@dataclass(frozen=True, slots=True)
class Project:
    id: int
    org_id: int
    title: str
    topic: str
    pillar: str
    stage: str
    status: str
    artefacts: dict

    @classmethod
    def load(cls, project_id: int) -> "Project":
        row = one("SELECT * FROM video_projects WHERE id = %s", (project_id,))
        if row is None:
            raise StageBlocked(f"Video project {project_id} no longer exists.")
        return cls(id=row["id"], org_id=row["org_id"], title=row["title"], topic=row["topic"],
                   pillar=row["pillar"], stage=row["stage"], status=row["status"],
                   artefacts=row["artefacts"] or {})


def create_project(*, org_id: int, topic: str, pillar: str, created_by: int) -> dict:
    """Start a project and queue its first stage.

    `topic` may be empty, which is the notebook's AUTO mode: the research stage picks within the
    pillar. An unknown pillar falls back to 'educational' rather than erroring, because the
    pillar only shapes a prompt and a typo should not lose the request.
    """
    row = one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage, status)
                 VALUES (%s, %s, %s, %s, 'research', 'queued') RETURNING *""",
              (org_id, topic.strip()[:500], pillar if pillar in PILLARS else "educational",
               created_by))
    _event(row["id"], row["org_id"], "research", "started", "Project created.")
    _queue(row["id"], "research", org_id=row["org_id"], delay=0)
    return row


def _event(project_id: int, org_id: int, stage: str, outcome: str, detail: str = "",
           seconds: float | None = None, usage: dict | None = None) -> None:
    q("""INSERT INTO video_project_events (org_id, project_id, stage, outcome, detail, seconds,
                                           input_tokens, output_tokens)
         VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
      (org_id, project_id, stage, outcome, detail[:2000], seconds,
       (usage or {}).get("input_tokens"), (usage or {}).get("output_tokens")))


def _queue(project_id: int, stage: str, *, org_id: int, delay: int | None = None) -> None:
    """Queue one stage. The idempotency key names the project and the stage, so re-queueing the
    same stage -- which a retry, a double click or an operator's manual nudge all do -- cannot
    produce two jobs that both spend model credit on the same work."""
    if stage in ("review", "done"):
        return  # terminal: a person acts next, there is no job
    jobs.enqueue(
        f"video_{stage}",
        {"project_id": project_id},
        org_id=org_id,
        run_after_seconds=STAGE_PACING_SECONDS if delay is None else delay,
        idempotency_key=f"video:{project_id}:{stage}",
        max_attempts=3,
    )


def _advance(project: Project, stage_done: str, artefacts: dict) -> None:
    """Record a stage's output and queue the next one, in that order.

    Writing first is what makes a failure between the two recoverable: the artefact is durable
    and the stage can be re-queued, whereas queueing first and crashing before the write would
    run the next stage against output that is not there.

    `artefacts` is merged rather than replaced, so a re-run of one stage cannot drop another's
    output.
    """
    nxt = STAGES[STAGES.index(stage_done) + 1]
    status = {"review": "awaiting_review", "done": "ready"}.get(nxt, "queued")
    q("""UPDATE video_projects
            SET artefacts = artefacts || %s::jsonb, stage = %s, status = %s,
                last_error = NULL, updated_at = now()
          WHERE id = %s""",
      (json.dumps(artefacts), nxt, status, project.id))
    _queue(project.id, nxt, org_id=project.org_id)


def _block(project: Project, reason: str) -> None:
    q("""UPDATE video_projects SET status = 'blocked', last_error = %s, updated_at = now()
          WHERE id = %s""", (reason[:2000], project.id))


# ---------------- stage runner ----------------

def _run_stage(stage: str, job: dict, fn) -> dict:
    """Shared wrapper: load, time, record, advance or block.

    Every handler goes through this so the event trail, the timing and the blocked/failed
    distinction are properties of the pipeline rather than things seven handlers each remember.
    """
    import time

    project = Project.load(int(job["payload"]["project_id"]))
    if project.status == "cancelled":
        return {"skipped": "project cancelled"}
    q("UPDATE video_projects SET status = 'running', updated_at = now() WHERE id = %s",
      (project.id,))
    started = time.monotonic()
    try:
        artefacts, usage = fn(project)
    except StageBlocked as exc:
        _block(project, str(exc))
        _event(project.id, project.org_id, stage, "skipped", str(exc),
               round(time.monotonic() - started, 2))
        # Returned, not raised: a blocked project is a correct outcome of running the job, and
        # raising would mark the job failed and retry it against a cause a retry cannot fix.
        return {"blocked": str(exc)}
    except Exception as exc:
        _event(project.id, project.org_id, stage, "failed", f"{type(exc).__name__}: {exc}",
               round(time.monotonic() - started, 2))
        q("""UPDATE video_projects SET status = 'queued', last_error = %s, updated_at = now()
              WHERE id = %s""", (f"{type(exc).__name__}: {exc}"[:2000], project.id))
        raise
    seconds = round(time.monotonic() - started, 2)
    _event(project.id, project.org_id, stage, "ok", "", seconds, usage)
    _advance(project, stage, artefacts)
    return {"stage": stage, "seconds": seconds, **({"usage": usage} if usage else {})}


# ---------------- stage 1: research ----------------

@jobs.handler("video_research")
def stage_research(job: dict) -> dict:
    return _run_stage("research", job, _research)


def _research(project: Project) -> tuple[dict, dict]:
    """Pick the topic and assemble the factual spine.

    The notebook's prompt asks for a CPM range, two affiliate placements, "at least 4
    counterintuitive or shocking facts with specific dollar amounts", and a viral probability.
    None of that survives: `llm.BRAND_BRIEF` forbids profit and return claims outright, and a
    prompt that solicits them produces a script the compliance stage will block two stages later,
    having already been paid for.

    What replaces it is the same structural idea -- a hook, seven beats, two re-engagement points
    -- grounded in `product_facts.json` instead of in invented numbers.
    """
    from . import llm

    pillar = project.pillar if project.pillar in PILLARS else "educational"
    ask = (f'Research this specific topic: "{project.topic}"' if project.topic
           else f"Choose the single best video topic for this pillar: {PILLARS[pillar]}")

    data = llm.complete_json(f"""You are the research lead for a VyomQuant educational video.

{ask}

Pillar: {PILLARS[pillar]}

Produce the factual spine for a 9-11 minute faceless video. Every factual claim must be one of:
a mechanism that is true by definition (how 1% TDS arithmetic works, what overfitting is, how
fees compound against frequent trading), a documented market structure fact, or a capability
from the product list in your brief. If you cannot support a claim, leave it out.

JSON keys:
  topic           the video title, max 70 characters
  hook            one opening statement, no question mark, no numbers you cannot support
  audience        who this is for, one sentence
  knowledge_gap   what they currently get wrong, one sentence
  facts           8-12 objects: {{"claim": ..., "basis": "why this is true", "hedge": true|false}}
                  hedge=true for anything approximate; the script will phrase it as such
  beats           exactly 7 objects: {{"title": ..., "point": ..., "takeaway": ...}}
  reengage        exactly 2 strings: mid-roll re-engagement lines that tease what is coming
  broll           8-12 short visual search phrases, each 2-4 words, concrete and filmable
  caption_stats   the numbers worth putting on screen, as strings; empty list if none qualify
""", max_tokens=3000)

    topic = (data.get("topic") or project.topic or "Systematic trading, explained").strip()[:200]
    if not data.get("beats"):
        raise StageBlocked("The research stage returned no story beats, so there is nothing to "
                           "script. Re-run it, or give the project an explicit topic.")
    q("UPDATE video_projects SET title = %s, topic = coalesce(nullif(topic, ''), %s) WHERE id = %s",
      (topic, topic, project.id))
    return {"research": data}, {}


# ---------------- stage 2: script ----------------

@jobs.handler("video_script")
def stage_script(job: dict) -> dict:
    return _run_stage("script", job, _script)


def _script(project: Project) -> tuple[dict, dict]:
    """Write the production script and the narration.

    Two outputs, as in the notebook: a marked-up production script and a clean narration track.
    The notebook splits them on a `---CLEAN---` divider the model is asked to emit, then falls
    back to stripping markers with regexes when the divider is missing. Asking for structured
    JSON removes the divider's failure mode entirely -- `llm.complete_json` already does the
    fence-stripping and parsing.
    """
    from . import llm

    research = project.artefacts.get("research") or {}
    if not research:
        raise StageBlocked("The research artefact is missing, so the script stage has no input. "
                           "Re-run the research stage.")

    facts = "\n".join(
        f"- {f.get('claim')}" + ("  [phrase as approximate]" if f.get("hedge") else "")
        for f in research.get("facts", []))
    beats = "\n".join(f"{i}. {b.get('title')}: {b.get('point')} -> {b.get('takeaway')}"
                      for i, b in enumerate(research.get("beats", []), 1))

    data = llm.complete_json(f"""Write the script for a 9-11 minute faceless VyomQuant video.

TITLE: {research.get('topic') or project.topic}
HOOK TO OPEN WITH: {research.get('hook')}
AUDIENCE: {research.get('audience')}
WHAT THEY GET WRONG: {research.get('knowledge_gap')}

USE ONLY THESE CLAIMS:
{facts}

FOLLOW THESE SEVEN BEATS IN ORDER:
{beats}

RE-ENGAGEMENT LINES (place one around 3 minutes and one around 6 minutes):
{json.dumps(research.get('reengage', []))}

Requirements:
- Open on the hook. No question. Not "in this video", not "today I will".
- Each beat ends on one concrete thing the viewer can do.
- Every number stated must come from the claim list above.
- Close with a 25-30 second call to action: subscribe, and the free resource. No profit talk.
- Spoken register: short sentences, active voice, no filler, no emoji.

JSON keys:
  narration   the spoken track only: continuous prose, no headings, no stage directions,
              no bracketed markers. This is what the voice reads.
  sections    one object per beat plus hook and cta:
              {{"label": ..., "narration": ..., "broll": "2-4 word visual", "overlay": "on-screen
              text or empty"}}
  short_hook  a 45-55 second standalone narration for the vertical cut: the hook plus the single
              strongest beat, ending on "the full breakdown is on the channel"
""", max_tokens=8000)

    narration = (data.get("narration") or "").strip()
    if len(narration.split()) < 400:
        raise StageBlocked(
            f"The script stage produced {len(narration.split())} words of narration, which is "
            f"under a minute of speech. Re-run it; if it repeats, the topic is probably too "
            f"narrow for a 10-minute video.")
    words = len(narration.split())
    return {"script": data, "estimated_minutes": round(words / WORDS_PER_MINUTE, 1)}, {}


# ---------------- stage 3: compliance ----------------

@jobs.handler("video_compliance")
def stage_compliance(job: dict) -> dict:
    return _run_stage("compliance", job, _compliance)


def _compliance(project: Project) -> tuple[dict, dict]:
    """Run the narration through the existing compliance gate. A blocking finding stops here.

    This is the stage the notebook has no equivalent of, and the reason it is a stage of its own
    rather than a check inside the script stage: the result has to be *stored*, reviewable and
    attributable. `compliance.check` returns the rule that fired and the text that fired it, and
    the reviewer sees the same rendering `/approvals` and `/admin/studio` already use for a
    draft, because it is the same structure.

    `channel='youtube'` and `kind='content'` so the gate applies the same rules it applies to a
    YouTube text draft -- a video script is content for a platform, and the disclaimer obligation
    does not change because the words are spoken.
    """
    script = project.artefacts.get("script") or {}
    narration = (script.get("narration") or "").strip()
    if not narration:
        raise StageBlocked("There is no narration to check. Re-run the script stage.")

    result = compliance.check(narration, "youtube", "content")
    stored = result.as_dict()
    q("UPDATE video_projects SET compliance = %s WHERE id = %s",
      (json.dumps(stored), project.id))

    if not result.ok:
        rules = ", ".join(f"{b['rule']} (\u201c{b['match']}\u201d)" for b in stored.get("blocking", []))
        raise StageBlocked(
            f"The narration was blocked by the compliance gate: {rules}. Edit the script on the "
            f"project page and re-run this stage. Nothing is rendered or uploaded while a "
            f"blocking finding stands.")

    # The gate's fixed text is what gets spoken -- it is the version that carries the ASCI
    # disclaimer the rules require. Taking the original here would voice an uncompliant script
    # and leave a compliant one in the database, which is the worst of both.
    narration = result.fixed_text or narration
    return {"narration_final": narration, "compliance_warnings": stored.get("warnings", [])}, {}


# ---------------- stage 4: voiceover ----------------

@jobs.handler("video_voiceover")
def stage_voiceover(job: dict) -> dict:
    return _run_stage("voiceover", job, _voiceover)


def _voiceover(project: Project) -> tuple[dict, dict]:
    """Synthesise the narration and the short's narration with edge-tts.

    `asyncio.run` in a worker thread, not the notebook's
    `asyncio.get_event_loop().run_until_complete`: that call raises `RuntimeError` when a loop is
    already running, which is always true inside a FastAPI process. Running it in a fresh thread
    with its own loop makes the same code correct whether the caller is a request or a worker
    tick.
    """
    ok, why = tts_available()
    if not ok:
        raise StageBlocked(why)

    narration = project.artefacts.get("narration_final") or ""
    short_hook = (project.artefacts.get("script") or {}).get("short_hook") or ""
    if not narration:
        raise StageBlocked("No approved narration to voice. Re-run the compliance stage.")

    out: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        main_path = Path(tmp) / "narration.mp3"
        _synthesise(narration, main_path)
        stored = storage.save_path(main_path, org_id=project.org_id, kind="voiceover",
                                   filename=f"project-{project.id}-narration.mp3")
        out["voiceover"] = {"key": stored.key, "bytes": stored.bytes,
                            "duration_s": _probe_duration(main_path)}

        if short_hook.strip():
            short_path = Path(tmp) / "short.mp3"
            _synthesise(short_hook, short_path, rate="+8%")
            stored_short = storage.save_path(short_path, org_id=project.org_id, kind="voiceover",
                                             filename=f"project-{project.id}-short.mp3")
            out["voiceover_short"] = {"key": stored_short.key, "bytes": stored_short.bytes,
                                      "duration_s": _probe_duration(short_path)}
    return out, {}


def _edge_tts_synthesise(text: str, destination: Path, *, voice: str, rate: str) -> Path:
    """One edge-tts call, in its own thread and its own event loop.

    `asyncio.run` in a worker thread, not `get_event_loop().run_until_complete`: that raises
    `RuntimeError` when a loop is already running, which is always true inside a FastAPI
    process. A fresh thread with its own loop makes the same code correct whether the caller is
    a request or a worker tick.
    """
    import asyncio
    import threading

    error: list[BaseException] = []

    def work():
        async def run():
            import edge_tts

            await edge_tts.Communicate(text, voice, rate=rate).save(str(destination))

        try:
            asyncio.run(run())
        except BaseException as exc:  # noqa: BLE001 - re-raised on the calling thread below
            error.append(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout=900)
    if error:
        raise error[0]
    if thread.is_alive():
        raise RuntimeError("Speech synthesis did not finish within 15 minutes.")
    return destination


# ---------------- the speech provider seam ----------------
#
# WHY THIS EXISTS, AND WHY IT IS THIS SMALL.
#
# edge-tts is free, keyless and good enough, so it stays the default and nothing here makes it
# optional. What it is not is the only plausible choice: a paid provider with better prosody is
# the obvious next step for advertisement narration, and the question worth settling *now* is
# whether adding one means editing the pipeline.
#
# It does not. The voiceover stage asks for "this text, at this rate, into this file" and the
# provider answers. Everything above it -- the compliance gate that approved the narration, the
# subtitle timing derived from the real audio duration, the storage call, the FFmpeg mux -- is
# written against an MP3 on disk and cannot tell which provider produced it.
#
# So adding ElevenLabs is a `register_voice_provider` call and a function, in a new module, with
# no edit to this one. It is deliberately NOT added here: a provider nobody has credentials for
# is untestable code, and an untested integration in the render path is worse than an absent
# one. The seam is the deliverable; the second provider is a decision with a bill attached.
#
# The interface takes `voice` and `rate` as strings because that is the vocabulary both
# providers already use, and passes them through rather than normalising them. A normalising
# layer would have to invent a neutral voice vocabulary, and there isn't one -- `en-US-GuyNeural`
# and an ElevenLabs voice id have nothing in common but being opaque identifiers.

@dataclass(frozen=True, slots=True)
class VoiceProvider:
    """One speech backend. `synthesise` writes an audio file and returns its path.

    `available` follows the same (ok, reason) contract as every other probe in this module, so
    a provider whose dependency is missing reports it on the studio page instead of failing a
    stage that has already paid for a script.
    """

    name: str
    available: Callable[[], tuple[bool, str]]
    synthesise: Callable[..., Path]
    #: What a deployment sets to choose a voice, named so the operator knows which variable to
    #: edit. A name, never a value -- the same rule the rest of the status surface follows.
    voice_env: str = "VIDEO_TTS_VOICE"
    rate_env: str = "VIDEO_TTS_RATE"


#: name -> provider. Registration is by import, like `jobs.HANDLERS`: a provider module that is
#: never imported is never selectable, and `tts_available()` says so by name rather than
#: failing obscurely.
VOICE_PROVIDERS: dict[str, VoiceProvider] = {}


def register_voice_provider(provider: VoiceProvider) -> VoiceProvider:
    VOICE_PROVIDERS[provider.name] = provider
    return provider


register_voice_provider(VoiceProvider(
    name="edge-tts",
    available=edge_tts_available,
    synthesise=_edge_tts_synthesise,
))


def voice_provider() -> VoiceProvider | None:
    """The configured provider, or None when `VIDEO_VOICE_PROVIDER` names an unknown one.

    None rather than a silent fallback to edge-tts. A deployment that asked for a paid provider
    and got the free one would produce a campaign in the wrong voice and no error to explain
    it, which is worse than refusing the stage with the variable named.
    """
    return VOICE_PROVIDERS.get(VOICE_PROVIDER)


def _synthesise(text: str, destination: Path, rate: str | None = None) -> Path:
    """Narration to an audio file, through the configured provider.

    The post-conditions are checked here rather than in each provider, so a new provider cannot
    forget them: a zero-byte file is a failure whichever backend produced it, and the render
    stage downstream would otherwise mux silence over a finished visual track.
    """
    provider = voice_provider()
    if provider is None:
        raise StageBlocked(tts_available()[1])
    ok, why = provider.available()
    if not ok:
        raise StageBlocked(f"{provider.name}: {why}")
    provider.synthesise(text, destination, voice=TTS_VOICE, rate=rate or TTS_RATE)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError(f"{provider.name} produced no audio.")
    return destination


# ---------------- stage 5: b-roll ----------------

@jobs.handler("video_broll")
def stage_broll(job: dict) -> dict:
    return _run_stage("broll", job, _broll)


def _veo_clips(project: Project) -> list[dict]:
    """Generated Veo scenes already stored for this project, in storyboard order.

    Imported inside the function because `veostudio` imports this module for `probe_media`, so
    a module-level import here would close the cycle -- the same deferred-import pattern `nav`
    uses for `readiness`. A failure to import costs the Veo clips and not the stage: a project
    whose footage is Pexels must not stop rendering because the Veo module is broken.
    """
    try:
        from . import veostudio

        return veostudio.ready_clips_for_project(project.id)
    except Exception:  # noqa: BLE001 - see docstring
        log.exception("could not read Veo clips for project %s", project.id)
        return []


def _visual_source(project: Project) -> str:
    """Which footage this project's visual track is built from: veo, pexels or mixed.

    Read from the project's own artefacts first so one campaign can differ from the default,
    then from `VIDEO_VISUAL_SOURCE`. 'mixed' is the default because it is the only one that
    cannot fail for want of material: Veo scenes lead, and Pexels fills whatever the storyboard
    did not cover.
    """
    chosen = str(project.artefacts.get("visual_source")
                 or os.getenv("VIDEO_VISUAL_SOURCE", "mixed")).strip().lower()
    return chosen if chosen in ("veo", "pexels", "creative", "mixed") else "mixed"


def _creative_clips(project: Project) -> list[dict]:
    """OBS recordings, Veo scenes and Vizard clips stored for this campaign, in cut order.

    Imported inside the function for the reason `_veo_clips` gives: `creative` imports this
    module for `probe_media`, so a module-level import here would close the cycle. A failure to
    import costs the creative clips and not the stage -- a project whose footage is Pexels must
    not stop rendering because the creative module is broken.
    """
    try:
        from . import creative

        return creative.ready_clips_for_project(project.id)
    except Exception:  # noqa: BLE001 - see docstring
        log.exception("could not read creative clips for project %s", project.id)
        return []


def _broll(project: Project) -> tuple[dict, dict]:
    """Assemble the visual track's source clips: generated Veo scenes, stock footage, or both.

    Missing footage is not a failure. The notebook falls back to a dark `ColorClip`, and that is
    the right instinct: a plain-background video with correct narration is publishable, and a
    stage that failed because a stock library was rate-limited would discard the voiceover above
    it. So the stage records what it got, and the render stage handles however many clips that
    turned out to be, including none.

    Clips are stored as assets rather than kept on local disk, because the render may run on a
    different host from the fetch.

    VEO SCENES ARE NOT A SECOND PIPELINE. A generated clip arrives here already stored and
    already registered in `media_assets` -- `veostudio` put it there through the same
    `storage.save_path` call this stage uses for a Pexels download. Both end up as
    `{"key": ..., "query": ...}` entries in one list, so `_visual_track` scales, crops and
    concatenates them with one filter chain and knows nothing about where any of them came
    from. That is what makes the mixed workflow work, and why adding Veo did not add an FFmpeg
    implementation.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    source = _visual_source(project)
    # 'creative' collects every creative provider's output -- OBS recordings first as real
    # product footage, then Veo scenes, then Vizard clips. 'veo' keeps its original narrower
    # meaning so an existing project's behaviour does not change under it, and 'mixed' prefers
    # the wider set because an OBS recording of the real product is better footage than stock.
    if source == "creative":
        generated = _creative_clips(project)
    elif source == "mixed":
        generated = _creative_clips(project) or _veo_clips(project)
    elif source == "veo":
        generated = _veo_clips(project)
    else:
        generated = []

    if source in ("veo", "creative"):
        if not generated:
            raise StageBlocked(
                "This project is set to use generated or recorded footage only, and none has "
                "been stored for it yet. Generate the campaign's scenes at /admin/veo, record "
                "it at /admin/creative/obs, or switch the project's visual source to mixed.")
        return {"broll": {"clips": generated, "source": source,
                          "note": f"{len(generated)} {source} clip(s)."}}, {}

    key = os.getenv(PEXELS_API_KEY_ENV, "").strip()
    research = project.artefacts.get("research") or {}
    queries = [str(x) for x in (research.get("broll") or [])][:12]
    sections = (project.artefacts.get("script") or {}).get("sections") or []
    queries += [str(s.get("broll")) for s in sections if s.get("broll")]
    # dict.fromkeys to de-duplicate while keeping the research's ordering, which is roughly the
    # narrative order and so roughly the order the clips should appear in.
    queries = [x for x in dict.fromkeys(q_ for q_ in queries if q_ and q_ != "None")][:14]

    if not key:
        # With Veo scenes present this is no longer the plain-background case: the storyboard
        # supplies the visual track and stock footage was only ever going to extend it.
        if generated:
            return {"broll": {"clips": generated, "source": "veo",
                              "note": f"{len(generated)} Veo scene(s); "
                                      f"{PEXELS_API_KEY_ENV} is not set, so no stock footage "
                                      f"was added."}}, {}
        return {"broll": {"clips": [], "note": f"{PEXELS_API_KEY_ENV} is not set; the render "
                                               f"will use a plain background."}}, {}

    # Generated scenes lead. They were written for this campaign's beats and were paid for;
    # stock footage extends the track when the storyboard is shorter than the narration.
    clips: list[dict] = list(generated)
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for index, query in enumerate(queries):
            try:
                url = _pexels_pick(query, key)
                if not url:
                    failures.append(query)
                    continue
                local = Path(tmp) / f"clip{index:02d}.mp4"
                request = urllib.request.Request(url, headers={"User-Agent": "VyomQuant-GrowthOS/1.0"})
                with urllib.request.urlopen(request, timeout=120) as response, local.open("wb") as fh:
                    shutil.copyfileobj(response, fh, length=1024 * 1024)
                stored = storage.save_path(local, org_id=project.org_id, kind="broll",
                                           filename=f"project-{project.id}-{index:02d}.mp4")
                clips.append({"key": stored.key, "query": query, "bytes": stored.bytes})
            except (urllib.error.URLError, TimeoutError, storage.StorageError, OSError) as exc:
                # One unavailable clip must not cost the others, and must not cost the stage.
                failures.append(f"{query}: {type(exc).__name__}")
                continue

    parts = []
    if generated:
        parts.append(f"{len(generated)} Veo scene(s)")
    parts.append(f"{len(clips) - len(generated)} stock clip(s)")
    if failures:
        parts.append(f"{len(failures)} of {len(queries)} searches returned nothing")
    return {"broll": {"clips": clips, "note": "; ".join(parts) + ".",
                      "source": "mixed" if generated else "pexels",
                      "failed": failures[:20]}}, {}


def _pexels_pick(query: str, api_key: str) -> str | None:
    """The best landscape file for one search, or None.

    Prefers the shortest matching clip, as the notebook does -- a 4-second clip cut into an
    18-second slot loops visibly, but a 40-second clip wastes bandwidth for a slot that will only
    use the head of it. Then the highest resolution at or above 1280 wide, so the downscale to
    1080p is a downscale.
    """
    import urllib.parse
    import urllib.request

    url = ("https://api.pexels.com/videos/search?"
           + urllib.parse.urlencode({"query": query, "per_page": 3,
                                     "orientation": "landscape", "size": "medium"}))
    request = urllib.request.Request(url, headers={
        "Authorization": api_key, "User-Agent": "VyomQuant-GrowthOS/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    videos = payload.get("videos") or []
    if not videos:
        return None
    chosen = min(videos, key=lambda v: v.get("duration") or 999)
    files = sorted(chosen.get("video_files") or [],
                   key=lambda f: f.get("width") or 0, reverse=True)
    if not files:
        return None
    return next((f["link"] for f in files if (f.get("width") or 0) >= 1280), files[0]["link"])


# ---------------- subtitles ----------------

def build_srt(narration: str, total_seconds: float) -> str:
    """An SRT track for the narration, timed against the real audio duration.

    This replaces the notebook's `TextClip` overlays, and it is a better answer to the same
    requirement for three reasons: the timing is derived from the audio rather than from
    `dur_main / (len(text_overlays) + 1)`, the file is itself a deliverable every platform
    accepts, and it needs no ImageMagick.

    Timing is proportional to word count per cue rather than measured per word -- edge-tts does
    not return word boundaries at this call level. Proportional allocation against the true total
    keeps cumulative drift at zero even though any single cue may be slightly early or late,
    which is the trade worth making for a caption track.
    """
    cues = _split_cues(narration)
    if not cues or total_seconds <= 0:
        return ""
    words = [max(1, len(c.split())) for c in cues]
    total_words = sum(words)
    lines, elapsed = [], 0.0
    for index, (text, count) in enumerate(zip(cues, words), start=1):
        span = total_seconds * count / total_words
        start, end = elapsed, min(elapsed + span, total_seconds)
        elapsed = end
        lines.append(f"{index}\n{_srt_time(start)} --> {_srt_time(end)}\n{text}\n")
    return "\n".join(lines)


def _split_cues(narration: str, max_chars: int = 84) -> list[str]:
    """Narration into caption-sized cues: sentence boundaries first, then a width cap."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", narration.strip()) if s.strip()]
    cues: list[str] = []
    for sentence in sentences:
        if len(sentence) <= max_chars:
            cues.append(sentence)
            continue
        current = ""
        for word in sentence.split():
            if current and len(current) + 1 + len(word) > max_chars:
                cues.append(current)
                current = word
            else:
                current = f"{current} {word}".strip()
        if current:
            cues.append(current)
    return cues


def _srt_time(seconds: float) -> str:
    whole = int(seconds)
    ms = int(round((seconds - whole) * 1000))
    if ms == 1000:  # rounding up at a second boundary
        whole, ms = whole + 1, 0
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d},{ms:03d}"


# ---------------- FFmpeg helpers ----------------

def _run_ffmpeg(args: list[str], *, timeout: int = 3600) -> None:
    """Run FFmpeg, raising with its own last words on failure.

    `-nostdin` because FFmpeg reads stdin for keyboard control and will consume the worker's if
    it has one. `-y` because every output path here is a fresh temporary file. The tail of stderr
    is the error message: FFmpeg says what it could not do on its last few lines, and the
    preceding hundred lines of build configuration are noise.
    """
    binary = shutil.which("ffmpeg")
    if not binary:
        raise StageBlocked(ffmpeg_available()[1])
    proc = subprocess.run([binary, "-nostdin", "-hide_banner", "-loglevel", "warning", "-y",
                           *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-6:])
        raise RuntimeError(f"ffmpeg exited {proc.returncode}: {tail}")


def _probe_duration(path: Path) -> float:
    """Duration in seconds via ffprobe, or 0.0 when it cannot be read.

    0.0 rather than an exception because this is also called on the voiceover, where a missing
    ffprobe on the web host should not fail a stage that otherwise succeeded. The render stage
    probes again and does fail without it, which is the right place for that to matter.
    """
    binary = shutil.which("ffprobe")
    if not binary:
        return 0.0
    try:
        proc = subprocess.run(
            [binary, "-v", "error", "-show_entries", "format=duration", "-of",
             "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=120)
        return float((proc.stdout or "0").strip() or 0)
    except (ValueError, subprocess.SubprocessError):
        return 0.0


def probe_media(path: Path) -> dict:
    """Full ffprobe output for a media file, as the dict `media_assets.probe` stores.

    Read from the file rather than taken from the uploader: dimensions, duration and codecs
    decide which platform variants are even possible, and a claim by the uploader is not a basis
    for telling a reviewer that a Reel can be produced.
    """
    binary = shutil.which("ffprobe")
    if not binary:
        raise StageBlocked(ffmpeg_available()[1])
    proc = subprocess.run(
        [binary, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         str(path)], capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError("ffprobe could not read this file; it may be corrupt or not media.")
    payload = json.loads(proc.stdout or "{}")
    streams = payload.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return {
        "width": video.get("width"),
        "height": video.get("height"),
        "duration_s": float((payload.get("format") or {}).get("duration") or 0) or None,
        "video_codec": video.get("codec_name"),
        "audio_codec": audio.get("codec_name"),
        "raw": payload,
    }


def _visual_track(clip_paths: list[Path], seconds: float, size: tuple[int, int],
                  destination: Path) -> Path:
    """Build a silent visual track of exactly `seconds` at `size`.

    Each source is scaled to cover the frame and centre-cropped, which is what makes a landscape
    source usable in a 9:16 frame without letterboxing -- the notebook's `crop` then `resize`,
    expressed as one filter chain so FFmpeg does it in a single pass.

    With no clips at all this produces the plain background. That is not a degraded special case
    to apologise for: it is the branch that keeps a missing stock-footage key from costing a
    render.
    """
    width, height = size
    if not clip_paths:
        _run_ffmpeg(["-f", "lavfi", "-i",
                     f"color=c=0x0A1628:s={width}x{height}:r={FPS}:d={seconds:.3f}",
                     "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                     str(destination)])
        return destination

    # Each clip takes an equal share, capped at 18 seconds so a long clip does not hold the
    # frame for a third of the video, and floored at 3 so a 40-clip project does not strobe.
    per_clip = max(3.0, min(18.0, seconds / len(clip_paths)))
    needed = max(1, math.ceil(seconds / per_clip))
    # Cycle the clips when there are fewer than the slots need. Reusing footage is visible and
    # acceptable; a video that stops before the narration does is not.
    ordered = [clip_paths[i % len(clip_paths)] for i in range(needed)]

    args: list[str] = []
    for path in ordered:
        args += ["-i", str(path)]
    chains = []
    for index in range(len(ordered)):
        chains.append(
            f"[{index}:v]trim=duration={per_clip:.3f},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,fps={FPS}[v{index}]")
    concat_inputs = "".join(f"[v{i}]" for i in range(len(ordered)))
    graph = (";".join(chains) + ";" + concat_inputs
             + f"concat=n={len(ordered)}:v=1:a=0[out]")
    _run_ffmpeg([*args, "-filter_complex", graph, "-map", "[out]",
                 "-t", f"{seconds:.3f}", "-c:v", "libx264", "-preset", "medium",
                 "-crf", "20", "-pix_fmt", "yuv420p", str(destination)])
    return destination


def _mux(video: Path, audio: Path, destination: Path, *, subtitles: Path | None = None,
         burn_in: bool = False) -> Path:
    """Combine the visual track and the narration into a deliverable.

    `-shortest` so the output ends with whichever track ends first, which after `_visual_track`
    built the video to the audio's length means both. Subtitles are burned in only for the
    vertical cut: a short is watched muted and a soft track would never be switched on, whereas
    the main cut should carry a selectable track so the viewer and the platform decide.
    """
    args = ["-i", str(video), "-i", str(audio)]
    maps = ["-map", "0:v:0", "-map", "1:a:0"]
    video_codec = ["-c:v", "copy"]
    if burn_in and subtitles is not None:
        # The filter needs the path escaped for its own parser: a Windows drive colon or a comma
        # in a temporary directory name would otherwise be read as filter syntax.
        escaped = str(subtitles).replace("\\", "/").replace(":", r"\:").replace(",", r"\,")
        args += ["-vf", (f"subtitles='{escaped}':force_style="
                         f"'FontName=DejaVu Sans,Fontsize=16,Outline=2,Alignment=2'")]
        video_codec = ["-c:v", "libx264", "-preset", "medium", "-crf", "20",
                       "-pix_fmt", "yuv420p"]
    elif subtitles is not None:
        args += ["-i", str(subtitles)]
        maps += ["-map", "2:s:0"]
        video_codec += ["-c:s", "mov_text"]
    _run_ffmpeg([*args, *maps, *video_codec, "-c:a", "aac", "-b:a", "160k",
                 "-movflags", "+faststart", "-shortest", str(destination)])
    return destination


def _thumbnail(video: Path, destination: Path, at_seconds: float = 3.0) -> Path:
    """A single frame as the thumbnail candidate.

    The notebook builds a composed thumbnail with Pillow, Unsplash and three font sizes. A frame
    extract is deliberately less: the title text belongs on a thumbnail a person approves, and
    requirement 4.5 already gives the reviewer a thumbnail field. Generating a branded image
    nobody signed off on and uploading it is the opposite of an approval workflow.
    """
    _run_ffmpeg(["-ss", f"{at_seconds:.2f}", "-i", str(video), "-frames:v", "1",
                 "-q:v", "3", str(destination)], timeout=300)
    return destination


# ---------------- stage 6: render ----------------

@jobs.handler("video_render")
def stage_render(job: dict) -> dict:
    return _run_stage("render", job, _render)


def _render(project: Project) -> tuple[dict, dict]:
    """Produce the landscape cut, the vertical cut, the caption track and a thumbnail frame.

    Everything is assembled in one temporary directory and stored as it completes, so a failure
    partway leaves the finished pieces recorded rather than discarding the lot. The main cut is
    stored before the short is attempted for exactly that reason: the main cut is the
    deliverable, and the short is a derivative worth retrying on its own.
    """
    ok, why = ffmpeg_available()
    if not ok:
        raise StageBlocked(why)

    voice = project.artefacts.get("voiceover") or {}
    if not voice.get("key"):
        raise StageBlocked("There is no voiceover to render against. Re-run the voiceover stage.")
    narration = project.artefacts.get("narration_final") or ""
    clips = (project.artefacts.get("broll") or {}).get("clips") or []

    out: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        audio = storage.fetch_to(voice["key"], tmpdir / "narration.mp3")
        duration = _probe_duration(audio)
        if duration <= 0:
            raise RuntimeError("The voiceover has no readable duration; re-run the voiceover "
                               "stage.")
        local_clips = []
        for index, clip in enumerate(clips):
            try:
                local_clips.append(storage.fetch_to(clip["key"], tmpdir / f"b{index:02d}.mp4"))
            except storage.StorageError:
                continue  # a clip that vanished from storage costs that clip, not the render

        srt_text = build_srt(narration, duration)
        srt_path = tmpdir / "captions.srt"
        if srt_text:
            srt_path.write_text(srt_text, encoding="utf-8")
            stored_srt = storage.save_path(srt_path, org_id=project.org_id, kind="caption",
                                           filename=f"project-{project.id}.srt")
            out["captions"] = {"key": stored_srt.key, "cues": srt_text.count("-->")}

        visual = _visual_track(local_clips, duration, LANDSCAPE, tmpdir / "visual.mp4")
        main = _mux(visual, audio, tmpdir / "main.mp4",
                    subtitles=srt_path if srt_text else None, burn_in=False)
        main_asset = _store_asset(project, main, kind="video", filename=f"{_slug(project)}-main.mp4")
        q("UPDATE video_projects SET main_asset_id = %s WHERE id = %s",
          (main_asset["id"], project.id))
        out["main"] = {"asset_id": main_asset["id"], "bytes": main_asset["bytes"],
                       "duration_s": float(main_asset["duration_s"] or 0)}

        thumb = _thumbnail(main, tmpdir / "thumb.jpg")
        thumb_asset = _store_asset(project, thumb, kind="image",
                                   filename=f"{_slug(project)}-thumb.jpg")
        out["thumbnail"] = {"asset_id": thumb_asset["id"]}

        short_voice = project.artefacts.get("voiceover_short") or {}
        if short_voice.get("key"):
            short_audio = storage.fetch_to(short_voice["key"], tmpdir / "short.mp3")
            short_seconds = min(_probe_duration(short_audio) or SHORT_MAX_SECONDS,
                                SHORT_MAX_SECONDS)
            short_srt = build_srt((project.artefacts.get("script") or {}).get("short_hook") or "",
                                  short_seconds)
            short_srt_path = tmpdir / "short.srt"
            if short_srt:
                short_srt_path.write_text(short_srt, encoding="utf-8")
            short_visual = _visual_track(local_clips, short_seconds, VERTICAL,
                                         tmpdir / "short_visual.mp4")
            short = _mux(short_visual, short_audio, tmpdir / "short.mp4",
                         subtitles=short_srt_path if short_srt else None, burn_in=True)
            short_asset = _store_asset(project, short, kind="video",
                                       filename=f"{_slug(project)}-short.mp4")
            q("UPDATE video_projects SET short_asset_ids = array_append(short_asset_ids, %s) "
              "WHERE id = %s AND NOT (%s = ANY(short_asset_ids))",
              (short_asset["id"], project.id, short_asset["id"]))
            out["short"] = {"asset_id": short_asset["id"],
                            "duration_s": float(short_asset["duration_s"] or 0)}
    return {"render": out}, {}


def _slug(project: Project) -> str:
    base = re.sub(r"[^A-Za-z0-9]+", "-", (project.title or project.topic or "video")).strip("-")
    return (base[:50] or "video").lower()


def _store_asset(project: Project, path: Path, *, kind: str, filename: str) -> dict:
    """Store a produced file and record it as a probed `media_assets` row.

    Probed at creation rather than later: the pipeline has the file open on local disk right
    here, and a variant planner that has to fetch a 300 MB render back from storage to read its
    dimensions is paying for information this moment already has.
    """
    stored = storage.save_path(path, org_id=project.org_id, kind=kind, filename=filename)
    probe = probe_media(path) if kind in ("video", "audio") else {}
    # `provider = 'render'` covers everything this function stores: the landscape cut, the
    # vertical cut and the thumbnail are all FFmpeg output from this pipeline. Without it the
    # library's "FFmpeg render" filter matched nothing, so the one provider whose cost is pure
    # compute was also the one nobody could find.
    return one(
        """INSERT INTO media_assets (org_id, kind, origin, provider, filename, mime, bytes,
                                     sha256, storage_key, width, height, duration_s,
                                     video_codec, audio_codec, probe)
           VALUES (%s, %s, 'generated', 'render', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (project.org_id, kind, stored.filename, stored.mime, stored.bytes, stored.sha256,
         stored.key, probe.get("width"), probe.get("height"), probe.get("duration_s"),
         probe.get("video_codec"), probe.get("audio_codec"),
         json.dumps(probe.get("raw")) if probe.get("raw") else None))


# ---------------- stage 7: SEO ----------------

@jobs.handler("video_seo")
def stage_seo(job: dict) -> dict:
    return _run_stage("seo", job, _seo)


def _seo(project: Project) -> tuple[dict, dict]:
    """The upload package: title, description with chapters, tags, pinned comment, short copy.

    Chapters are computed from the rendered duration rather than asked for as the notebook's
    fixed `0:00 / 1:30 / 3:00 / ...` list, which is wrong for any video that is not exactly ten
    minutes and which YouTube silently rejects when a timestamp exceeds the runtime.
    """
    from . import llm

    research = project.artefacts.get("research") or {}
    script = project.artefacts.get("script") or {}
    duration = float(((project.artefacts.get("render") or {}).get("main") or {})
                     .get("duration_s") or 0)
    sections = [s for s in (script.get("sections") or []) if s.get("label")]
    chapters = _chapters(sections, duration)

    data = llm.complete_json(f"""Write the YouTube upload package for this VyomQuant video.

TITLE WORKED ON SO FAR: {project.title or research.get('topic')}
AUDIENCE: {research.get('audience')}
WHAT IT TEACHES: {research.get('knowledge_gap')}
BEAT LABELS IN ORDER: {json.dumps([s.get('label') for s in sections])}
RUNTIME: {int(duration // 60)} minutes {int(duration % 60)} seconds

JSON keys:
  title        max 70 characters, states what the viewer learns, no clickbait, no profit framing
  description  first line is a 140-character hook; then roughly 180 words on what the video
               covers; do not include a chapter list, it is added separately
  tags         22-30 short tags as a list of strings
  pinned       one pinned comment: a question that invites a real answer, max 3 sentences
  short_title  for the vertical cut, max 70 characters, ends with #Shorts
  short_text   an 80-word description for the vertical cut
  thumbnail    four words maximum, for a thumbnail a designer will set
""", max_tokens=2500)

    description = (data.get("description") or "").strip()
    if chapters:
        description += "\n\nChapters\n" + "\n".join(chapters)
    data["description"] = description
    data["chapters"] = chapters
    return {"seo": data}, {}


def _chapters(sections: list[dict], duration: float) -> list[str]:
    """Chapter list from the beat labels, spread across the real runtime.

    YouTube requires the first chapter at 0:00 and at least three chapters, each at least ten
    seconds long. Fewer than three beats, or a runtime too short to satisfy that, returns no
    chapters rather than an invalid list that the upload would reject.
    """
    if duration <= 0 or len(sections) < 3 or duration / len(sections) < 10:
        return []
    step = duration / len(sections)
    out = []
    for index, section in enumerate(sections):
        at = int(index * step)
        out.append(f"{at // 60}:{at % 60:02d} {str(section.get('label'))[:60]}")
    return out


# ---------------- operator actions ----------------

def retry_stage(project_id: int, stage: str, *, actor_id: int | None = None) -> None:
    """Re-run one stage. The project's status returns to queued and the stage pointer moves back.

    The idempotency key is cleared from any previous job for this stage first, otherwise
    `jobs.enqueue` would find the old key and return the completed job instead of queueing new
    work -- the correct behaviour for a duplicate request and the wrong behaviour for a
    deliberate re-run.
    """
    if stage not in STAGES or stage in ("review", "done"):
        raise ValueError(f"{stage!r} is not a re-runnable pipeline stage")
    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key = %s AND status IN ('done', 'failed', 'cancelled')""",
      (f"video:{project_id}:{stage}",))
    row = one("SELECT org_id FROM video_projects WHERE id = %s", (project_id,))
    if row is None:
        raise ValueError(f"no such video project: {project_id}")
    q("""UPDATE video_projects SET stage = %s, status = 'queued', last_error = NULL,
                                   updated_at = now()
          WHERE id = %s""", (stage, project_id))
    _event(project_id, row["org_id"], stage, "started",
           f"Re-run requested by user {actor_id}." if actor_id else "Re-run requested.")
    _queue(project_id, stage, org_id=row["org_id"], delay=0)


def edit_narration(project_id: int, narration: str, *, actor_id: int | None = None) -> dict:
    """Replace the narration and re-run the compliance stage over the new text.

    The path a blocked project takes back to running. Editing does **not** mark it compliant:
    the text goes back through `compliance.check()` from the compliance stage, so an edit that
    removes one blocking phrase and introduces another is caught rather than trusted.
    """
    row = one("SELECT org_id FROM video_projects WHERE id = %s", (project_id,))
    if row is None:
        raise ValueError(f"no such video project: {project_id}")
    q("""UPDATE video_projects
            SET artefacts = jsonb_set(artefacts, '{script,narration}', %s::jsonb, true),
                updated_at = now()
          WHERE id = %s""", (json.dumps(narration.strip()), project_id))
    _event(project_id, row["org_id"], "compliance", "started",
           f"Narration edited by user {actor_id}." if actor_id else "Narration edited.")
    retry_stage(project_id, "compliance", actor_id=actor_id)
    return {"ok": True}


def cancel_project(project_id: int) -> None:
    """Stop a project and its queued work. Artefacts and events are kept.

    Cancelling cancels the jobs too, which matters because a queued render job holds no
    reference to the project's status at claim time -- `_run_stage` checks it, but a job that
    never runs is cheaper than one that runs and discovers it should not have.
    """
    q("UPDATE video_projects SET status = 'cancelled', updated_at = now() WHERE id = %s",
      (project_id,))
    q("""UPDATE jobs SET status = 'cancelled', updated_at = now()
          WHERE status = 'queued' AND idempotency_key LIKE %s""", (f"video:{project_id}:%",))
