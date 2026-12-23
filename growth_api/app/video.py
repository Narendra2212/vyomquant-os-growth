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
#: the correct answer to a rate limit. Set it to 60 if running against a rate-limited key.
STAGE_PACING_SECONDS = int(os.getenv("VIDEO_STAGE_PACING_SECONDS", "0"))

#: x264 speed for the deliverables. 'veryfast' is several times quicker than 'medium' on the
#: worker's two cores for a barely visible difference at this bitrate, and every platform
#: re-encodes uploads anyway. Set VIDEO_X264_PRESET=medium to trade time for file size.
X264_PRESET = os.getenv("VIDEO_X264_PRESET", "medium").strip() or "medium"
X264_CRF = os.getenv("VIDEO_X264_CRF", "19").strip() or "19"
#: The silent visual track is re-encoded by the branding pass, so it is an intermediate: encoded
#: as fast as possible at near-lossless quality, never published.
INTERMEDIATE = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p"]


def _final_codec() -> list[str]:
    # High profile, constant 30 fps and a 2-second keyframe interval: smooth seeking and the
    # settings YouTube, Instagram and TikTok recommend for uploads. CRF 19 + medium is
    # visibly cleaner on text and gradients than the old veryfast/21, at about 2x encode time.
    return ["-c:v", "libx264", "-preset", X264_PRESET, "-crf", X264_CRF, "-profile:v", "high",
            "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", str(FPS * 2)]


#: Target geometry. Landscape for the main cut, vertical for the short.
LANDSCAPE = (1920, 1080)
VERTICAL = (1080, 1920)
FPS = int(os.getenv("VIDEO_FPS", "30"))

#: Narration speaking rate, words per minute, used to estimate subtitle timing before the audio
#: exists and to sanity-check script length. Measured from edge-tts output at the default rate;
#: it is an estimate and the subtitle builder rescales it against the real audio duration.
WORDS_PER_MINUTE = int(os.getenv("VIDEO_WORDS_PER_MINUTE", "130"))

#: Video lengths. A project carries `artefacts.length = {"kind", "seconds"}`; projects created
#: before lengths existed have none and are the original long format.
LENGTHS: dict[str, dict] = {
    "short": {"label": "short (under a minute)", "seconds": 45, "beats": 1, "facts": "2-4",
              "reengage": 0},
    "standard": {"label": "3-5 minute", "seconds": 240, "beats": 4, "facts": "5-8",
                 "reengage": 1},
    "long": {"label": "9-11 minute", "seconds": 600, "beats": 7, "facts": "8-12",
             "reengage": 2},
}


def resolve_length(choice: str = "", topic: str = "") -> dict:
    """The length to make: an explicit choice, else a duration written in the topic
    ("20 second", "3 min"), else the long format."""
    import re

    choice = (choice or "").strip().lower()
    if choice in LENGTHS:
        return {"kind": choice, "seconds": LENGTHS[choice]["seconds"]}
    text = (topic or "").lower()
    seconds = None
    m = re.search(r"(\d{1,3})\s*(?:-|\s)?(?:s|sec|secs|second|seconds)\b", text)
    if m:
        seconds = int(m.group(1))
    else:
        m = re.search(r"(\d{1,2})\s*(?:-|\s)?(?:m|min|mins|minute|minutes)\b", text)
        if m:
            seconds = int(m.group(1)) * 60
    if not seconds:
        return {"kind": "long", "seconds": LENGTHS["long"]["seconds"]}
    seconds = max(15, min(900, seconds))
    kind = "short" if seconds <= 90 else "standard" if seconds <= 390 else "long"
    return {"kind": kind, "seconds": seconds}


def _length(project) -> dict:
    found = (project.artefacts or {}).get("length") or {}
    kind = found.get("kind") if found.get("kind") in LENGTHS else "long"
    return {"kind": kind, "seconds": int(found.get("seconds") or LENGTHS[kind]["seconds"]),
            **{k: v for k, v in LENGTHS[kind].items() if k != "seconds"}}


def _target_words(length: dict) -> int:
    return max(30, int(length["seconds"] * WORDS_PER_MINUTE / 60))

#: Voice for edge-tts. Free and keyless, which is why the notebook chose it and why it survives
#: the port. A different locale is a configuration change, not a code change: the voice name
#: carries the language, so `en-US-GuyNeural` -> `hi-IN-MadhurNeural` is the whole edit.
TTS_VOICE = os.getenv("VIDEO_TTS_VOICE", "en-US-GuyNeural")


def tts_voice() -> str:
    """The edge-tts voice: the current project's narrator when one is being voiced, else the
    configured voice (Setup can change it without a restart)."""
    from . import looks

    chosen = looks.CURRENT_VOICE.get(None)
    if chosen and chosen in looks.VOICES:
        return looks.VOICES[chosen]["edge"]
    return os.getenv("VIDEO_TTS_VOICE", "").strip() or TTS_VOICE
TTS_RATE = os.getenv("VIDEO_TTS_RATE", "-8%")  # calm and clear, not rushed

#: Which speech provider the voiceover stage uses. edge-tts by default, and that default is a
#: commitment rather than a placeholder: it is free, needs no key, and every existing project
#: was voiced with it.
VOICE_PROVIDER = os.getenv("VIDEO_VOICE_PROVIDER", "edge-tts").strip().lower() or "edge-tts"

#: Pexels supplies b-roll. Optional: without a key the render falls back to a plain background,
#: which is a worse video and not a failed one.

#: Longest short-form cut, in seconds. Instagram Reels and YouTube Shorts both accept more now,
#: but the cut is a hook rather than a second video and 58s keeps it inside every platform's
#: Shorts treatment.
SHORT_MAX_SECONDS = int(os.getenv("VIDEO_SHORT_MAX_SECONDS", "58"))

#: The ordered pipeline. `video_projects.stage` holds the *next* stage to run, so advancing is
#: a lookup in this tuple rather than a branch per stage.
STAGES: tuple[str, ...] = ("research", "script", "compliance", "storyboard", "voiceover",
                           "broll", "render", "seo", "review", "done")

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


class StageDeferred(RuntimeError):
    """A stage should run again later, not fail or block: the self-hosted GPU could not be
    started because AWS had no capacity. `_run_stage` re-queues the same stage after `seconds`
    and leaves the project queued, with the reason shown on its page."""

    def __init__(self, reason: str, seconds: int = 900):
        super().__init__(reason)
        self.seconds = seconds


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
        return False, (f"VIDEO_VOICE_PROVIDER is {_provider_name()!r}, which is not a registered "
                       f"speech provider. Registered: {known}.")
    ok, why = provider.available()
    return ok, (why if ok else f"{provider.name}: {why}")


def pixabay_available() -> tuple[bool, str]:
    if not os.getenv("PIXABAY_API_KEY", "").strip():
        return False, ("PIXABAY_API_KEY is empty: stock-footage scenes become motion graphics. "
                       "Free key at pixabay.com/api/docs.")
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
        # Reported because a missing font is not cosmetic: with VIDEO_DISCLAIMER_IN_VIDEO on,
        # the render blocks rather than shipping without the risk disclosure.
        "overlay font": font_available(),
        "stock footage": pixabay_available(),
        "motion graphics": _hyperframes_available(),
        "grok": (bool(os.getenv("XAI_API_KEY", "").strip()),
                 "configured" if os.getenv("XAI_API_KEY", "").strip()
                 else "XAI_API_KEY is empty; every model stage will fail."),
        "storage": ((True, f"local backend at {storage.MEDIA_ROOT}")
                    if storage.backend() == "local" else (s3_ok, s3_why)),
    }


def _hyperframes_available() -> tuple[bool, str]:
    from . import hyperframes
    return hyperframes.available()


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


#: A pasted script shorter than this is a note, not a video.
MIN_PASTED_WORDS = 60
MAX_PASTED_CHARS = 60_000


def create_project(*, org_id: int, topic: str, pillar: str, created_by: int,
                   script: str = "", direction: str = "", approve_script: bool = False,
                   length: str = "", engine: str = "", voice: str = "",
                   theme: str = "", ai_style: str = "",
                   extra_artefacts: dict | None = None) -> dict:
    """Start a project and queue its first stage.

    `topic` may be empty, which is the notebook's AUTO mode: the research stage picks within the
    pillar. An unknown pillar falls back to 'educational' rather than erroring, because the
    pillar only shapes a prompt and a typo should not lose the request.

    `script`, when given, is the operator's own full script: it is narrated word for word, and
    the research and script stages only structure it (sections, B-roll cues, the Short) instead
    of writing one. `direction` is a free-text instruction (tone, visuals, audience) that shapes
    that structuring and the upload copy. Both still pass the compliance stage.

    `approve_script` pauses the project after the compliance stage, with status
    'awaiting_script', until a person approves the AI-written narration on the video page
    (`approve_script()`). Nothing is voiced, fetched or rendered before then, so a script that
    is wrong costs one model call rather than a render. A pasted script is the operator's own
    words, so it never waits.
    """
    topic, direction = clean_topic(topic, direction)
    script = (script or "").strip()[:MAX_PASTED_CHARS]
    if script and len(script.split()) < MIN_PASTED_WORDS:
        raise ValueError(f"The pasted script has {len(script.split())} words; a video needs at "
                         f"least {MIN_PASTED_WORDS}. Paste the full script, or leave it empty "
                         f"to have one written.")
    artefacts = dict(extra_artefacts) if extra_artefacts else {}
    if script:
        artefacts["user_script"] = script
    if (direction or "").strip():
        artefacts["direction"] = direction.strip()[:MAX_DIRECTION_CHARS]
    from . import looks, storyboard
    artefacts["voice"] = voice if voice in looks.VOICES else looks.DEFAULT_VOICE
    artefacts["theme"] = theme if theme in looks.THEMES else looks.DEFAULT_THEME
    artefacts["ai_style"] = ai_style if ai_style in looks.AI_STYLES else looks.DEFAULT_AI_STYLE
    artefacts["engine"] = engine if engine in (storyboard.ENGINE, "classic") \
        else storyboard.default_engine()
    # A pasted script is the operator's own words, but a storyboard project still shows its
    # scenes for approval when asked: the pictures are new.
    if approve_script and (not script or artefacts["engine"] == storyboard.ENGINE):
        artefacts["approve_script"] = True
    if not script:
        artefacts["length"] = resolve_length(length, topic)
    row = one("""INSERT INTO video_projects (org_id, topic, pillar, created_by, stage, status,
                                             artefacts)
                 VALUES (%s, %s, %s, %s, 'research', 'queued', %s::jsonb) RETURNING *""",
              (org_id, topic.strip()[:500], pillar if pillar in PILLARS else "educational",
               created_by, json.dumps(artefacts)))
    _event(row["id"], row["org_id"], "research", "started",
           "Project created from a pasted script." if script else "Project created.")
    _queue(row["id"], "research", org_id=row["org_id"], delay=0)
    return row


#: A direction can carry a whole draft script or outline that the video is to be based on.
MAX_DIRECTION_CHARS = 8000


def clean_topic(topic: str, direction: str = "") -> tuple[str, str]:
    """A topic box sometimes receives a whole pasted object (a YouTube package: title,
    thumbnail text, chapters, description). Seen in production: the script was written from the
    raw JSON and tripped the compliance gate. Its title becomes the topic and the rest is kept as
    direction, so nothing pasted is lost."""
    raw = (topic or "").strip()
    body = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
    if not body.startswith("{"):
        return raw, direction
    try:
        data = json.loads(body)
    except ValueError:
        # Cut off (a stored topic is capped at 500 characters, seen on project 15) or slightly
        # malformed: read the string fields that are complete.
        found = re.findall(r'"([A-Za-z_]+)"\s*:\s*"((?:[^"\\]|\\.)*)"', body)
        if not found:
            return raw, direction
        data = {}
        for key, value in found:
            if key == "title" and "title" in data:
                data.setdefault("chapters", []).append(value)   # later titles are chapters
            else:
                data.setdefault(key, value)
    if not isinstance(data, dict):
        return raw, direction
    title = next((str(data[k]).strip() for k in ("title", "topic", "headline", "thumbnail_text")
                  if isinstance(data.get(k), str) and data[k].strip()), "")
    if not title:
        return raw, direction
    rest = {k: v for k, v in data.items() if k not in ("title", "topic", "headline")}
    lines = []
    for key, value in rest.items():
        if isinstance(value, list):
            items = [v.get("title") or v.get("text") or json.dumps(v, ensure_ascii=False)
                     if isinstance(v, dict) else str(v) for v in value]
            lines.append(f"{key.replace('_', ' ')}: " + "; ".join(i for i in items if i))
        elif value not in (None, ""):
            lines.append(f"{key.replace('_', ' ')}: {value}")
    extra = "Pasted brief (use as guidance, not as text to read out):\n" + "\n".join(lines) \
        if lines else ""
    merged = "\n\n".join(x for x in ((direction or "").strip(), extra) if x)
    return title[:300], merged[:MAX_DIRECTION_CHARS]


def waits_for_script_approval(artefacts: dict) -> bool:
    return bool(artefacts.get("approve_script")) and not artefacts.get("script_approved")


def approve_script(project_id: int, *, actor_id: int | None = None,
                   narration: str | None = None) -> str:
    """Approve the narration of a project waiting at 'awaiting_script' and start the video.

    With edited `narration`, the edit is saved and goes back through the compliance stage
    first (as any edit does), then continues straight on to voiceover, footage and render
    without asking again. Returns 'started' or 'rechecking'. Raises ValueError when the
    project is not waiting for approval.
    """
    row = one("SELECT org_id, status, stage, artefacts FROM video_projects WHERE id = %s",
              (project_id,))
    if row is None:
        raise ValueError(f"no such video project: {project_id}")
    if row["status"] != "awaiting_script":
        raise ValueError("This project is not waiting for a script approval.")
    q("""UPDATE video_projects
            SET artefacts = artefacts || '{"script_approved": true}'::jsonb, updated_at = now()
          WHERE id = %s""", (project_id,))
    current = ((row["artefacts"] or {}).get("script") or {}).get("narration") or ""
    edited = (narration or "").strip()
    if edited and " ".join(edited.split()) != " ".join(current.split()):
        edit_narration(project_id, edited, actor_id=actor_id)
        _event(project_id, row["org_id"], "compliance", "ok",
               f"Script approved with edits by user {actor_id}.")
        return "rechecking"
    q("""UPDATE video_projects SET status = 'queued', last_error = NULL, updated_at = now()
          WHERE id = %s""", (project_id,))
    nxt = row["stage"] if row["stage"] in ("voiceover", "broll", "render") else "voiceover"
    _event(project_id, row["org_id"], nxt, "started",
           f"Script approved by user {actor_id}; making the video." if actor_id
           else "Script approved; making the video.")
    # A re-make after scene edits: clear the finished-job keys so the stages run again (their
    # caches make unchanged scenes free).
    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key = ANY(%s) AND status IN ('done', 'failed', 'cancelled')""",
      ([f"video:{project_id}:{s}" for s in ("voiceover", "broll", "render", "seo")],))
    _queue(project_id, nxt, org_id=row["org_id"], delay=0)
    return "started"


def _event(project_id: int, org_id: int, stage: str, outcome: str, detail: str = "",
           seconds: float | None = None, usage: dict | None = None) -> None:
    q("""INSERT INTO video_project_events (org_id, project_id, stage, outcome, detail, seconds,
                                           input_tokens, output_tokens, cost_usd)
         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
      (org_id, project_id, stage, outcome, detail[:2000], seconds,
       (usage or {}).get("input_tokens"), (usage or {}).get("output_tokens"),
       (usage or {}).get("cost_usd")))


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
    merged = {**project.artefacts, **artefacts}
    storyboarded = merged.get("engine") == "storyboard"
    nxt = STAGES[STAGES.index(stage_done) + 1]
    if nxt == "storyboard" and not storyboarded:
        nxt = "voiceover"            # classic projects have no scenes to design
    status = {"review": "awaiting_review", "done": "ready"}.get(nxt, "queued")
    # The approval pause, before anything costly (voice, footage, render): after the
    # storyboard for scene projects (script and scenes are approved together), after
    # compliance for classic ones. The stage pointer moves on so approving only queues it.
    hold = stage_done == ("storyboard" if storyboarded else "compliance") and \
        waits_for_script_approval(merged)
    if hold:
        status = "awaiting_script"
    q("""UPDATE video_projects
            SET artefacts = artefacts || %s::jsonb, stage = %s, status = %s,
                last_error = NULL, updated_at = now()
          WHERE id = %s""",
      (json.dumps(artefacts), nxt, status, project.id))
    if hold:
        _notify_script_ready(project)
        return
    if nxt == "review":
        _notify(project, "video_ready", "Video ready to watch and approve",
                "The video is rendered. Watch it, then approve it or ask for a new version.")
    _queue(project.id, nxt, org_id=project.org_id)


def _notify(project: "Project", kind: str, title: str, body: str) -> None:
    try:
        from . import notify
        row = one("SELECT created_by FROM video_projects WHERE id = %s", (project.id,))
        if row and row["created_by"]:
            notify.notify([row["created_by"]], category="content", kind=kind, title=title,
                          body=body, link=f"/admin/video/{project.id}",
                          entity_type="video_project", entity_id=project.id,
                          dedupe_key=f"{kind}:{project.id}:{int(__import__('time').time() // 60)}",
                          org_id=project.org_id)
    except Exception:  # noqa: BLE001 - a notification must never stop the pipeline
        log.exception("could not notify %s for project %s", kind, project.id)


def _notify_script_ready(project: "Project") -> None:
    """Tell the person who started the project that its script is ready to approve."""
    try:
        from . import notify
        row = one("SELECT created_by, topic, title FROM video_projects WHERE id = %s",
                  (project.id,))
        if row and row["created_by"]:
            notify.notify([row["created_by"]], category="content", kind="video_script_ready",
                          title="Video script ready to approve",
                          dedupe_key=f"video-script:{project.id}", org_id=project.org_id,
                          body=f"Approve or edit the script for "
                               f"\"{(row['title'] or row['topic'] or 'your video')[:80]}\" and "
                               f"the video is made straight away.",
                          link=f"/admin/video/{project.id}", entity_type="video_project",
                          entity_id=project.id)
    except Exception:  # noqa: BLE001 - a notification must never stop the pipeline
        log.exception("could not notify about script for project %s", project.id)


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
    from . import llm
    try:
        with llm.usage_meter() as metered:
            artefacts, usage = fn(project)
        if metered["calls"]:
            usage = {**(usage or {}), "input_tokens": metered["input_tokens"],
                     "output_tokens": metered["output_tokens"],
                     "cost_usd": round(metered["cost_usd"], 6)}
    except StageDeferred as exc:
        _event(project.id, project.org_id, stage, "skipped", f"Waiting: {exc}",
               round(time.monotonic() - started, 2))
        q("""UPDATE video_projects SET status = 'queued', last_error = %s, updated_at = now()
              WHERE id = %s""", (f"Waiting: {exc}"[:2000], project.id))
        # A fresh key: the stage's own key belongs to the job that is running now.
        jobs.enqueue(f"video_{stage}", {"project_id": project.id}, org_id=project.org_id,
                     run_after_seconds=exc.seconds, max_attempts=3,
                     idempotency_key=f"video:{project.id}:{stage}:wait:{int(time.time())}")
        return {"deferred": str(exc), "retry_in_s": exc.seconds}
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

    if project.artefacts.get("user_script"):
        return _research_from_script(project)
    pillar = project.pillar if project.pillar in PILLARS else "educational"
    length = _length(project)
    ask = (f'Research this specific topic: "{project.topic}"' if project.topic
           else f"Choose the single best video topic for this pillar: {PILLARS[pillar]}")

    data = llm.complete_json(f"""You are the research lead for a VyomQuant educational video.

{ask}

Pillar: {PILLARS[pillar]}
{_direction_block(project)}
Produce the factual spine for a {length['label']} faceless video (about {length['seconds']}
seconds of narration). Every factual claim must be one of:
a mechanism that is true by definition (how 1% TDS arithmetic works, what overfitting is, how
fees compound against frequent trading), a documented market structure fact, or a capability
from the product list in your brief. If you cannot support a claim, leave it out.

JSON keys:
  topic           the video title, max 70 characters
  hook            one opening statement, no question mark, no numbers you cannot support
  audience        who this is for, one sentence
  knowledge_gap   what they currently get wrong, one sentence
  facts           {length['facts']} objects: {{"claim": ..., "basis": "why this is true", "hedge": true|false}}
                  hedge=true for anything approximate; the script will phrase it as such
  beats           exactly {length['beats']} objects: {{"title": ..., "point": ..., "takeaway": ...}}
  reengage        exactly {length['reengage']} strings: mid-roll lines that tease what is coming
  broll           8-12 short visual search phrases, each 2-4 words, concrete and filmable
  caption_stats   the numbers worth putting on screen, as strings; empty list if none qualify
""", max_tokens=3000, channel="youtube",
       knowledge=f"{project.topic or ''} {PILLARS[pillar]}", task="video")

    topic = (data.get("topic") or project.topic or "Systematic trading, explained").strip()[:200]
    if not data.get("beats"):
        raise StageBlocked("The research stage returned no story beats, so there is nothing to "
                           "script. Re-run it, or give the project an explicit topic.")
    q("UPDATE video_projects SET title = %s, topic = coalesce(nullif(topic, ''), %s) WHERE id = %s",
      (topic, topic, project.id))
    return {"research": data}, {}


def _narration_of(data: dict) -> str:
    """The spoken text from a script answer. Some answers put it only in the sections, or nest
    it; those are joined rather than thrown away."""
    narration = data.get("narration")
    if isinstance(narration, list):
        narration = " ".join(str(x) for x in narration)
    narration = str(narration or "").strip()
    parts = [str(sec.get("narration") or "").strip() for sec in (data.get("sections") or [])
             if isinstance(sec, dict)]
    joined = " ".join(p for p in parts if p)
    return joined if len(joined.split()) > len(narration.split()) else narration


def _direction_block(project: Project) -> str:
    """The operator's direction -- or an approved draft script the video must follow -- for the
    research and script prompts. Empty when there is none."""
    direction = str(project.artefacts.get("direction") or "").strip()
    if not direction:
        return ""
    return ("\nOPERATOR'S DIRECTION (follow it; where it gives a draft script or outline, keep "
            "its hook, structure and examples, written as spoken narration):\n"
            + direction + "\n")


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

    if project.artefacts.get("user_script"):
        return _script_from_paste(project)
    research = project.artefacts.get("research") or {}
    if not research:
        raise StageBlocked("The research artefact is missing, so the script stage has no input. "
                           "Re-run the research stage.")

    facts = "\n".join(
        f"- {f.get('claim')}" + ("  [phrase as approximate]" if f.get("hedge") else "")
        for f in research.get("facts", []))
    beats = "\n".join(f"{i}. {b.get('title')}: {b.get('point')} -> {b.get('takeaway')}"
                      for i, b in enumerate(research.get("beats", []), 1))

    length = _length(project)
    words_wanted = _target_words(length)
    short = length["kind"] == "short"
    reengage = (f"RE-ENGAGEMENT LINES (spread them through the middle):\n"
                f"{json.dumps(research.get('reengage', []))}\n" if length["reengage"] else "")
    cta = ("End with one short call to action (one sentence): follow for more." if short else
           "Close with a 20-30 second call to action: subscribe, and the free resource.")
    short_key = ("short_hook  the same text as narration" if short else
                 "short_hook  a 45-55 second standalone narration for the vertical cut: the hook "
                 "plus the single\n              strongest beat, ending on \"the full breakdown "
                 "is on the channel\"")
    prompt = f"""Write the script for a {length['label']} faceless VyomQuant video.
The narration must be about {words_wanted} words (within 15%), which is about
{length['seconds']} seconds spoken.

TITLE: {research.get('topic') or project.topic}
HOOK TO OPEN WITH: {research.get('hook')}
AUDIENCE: {research.get('audience')}
WHAT THEY GET WRONG: {research.get('knowledge_gap')}

USE ONLY THESE CLAIMS:
{facts}

FOLLOW THESE BEATS IN ORDER:
{beats}

{reengage}{_direction_block(project)}
Requirements:
- Open on the hook. No question. Not "in this video", not "today I will".
- Each beat ends on one concrete thing the viewer can do.
- Every number stated must come from the claim list above.
- {cta} No profit talk.
- Spoken register: short sentences, active voice, no filler, no emoji.

JSON keys:
  narration   the spoken track only: continuous prose, no headings, no stage directions,
              no bracketed markers. This is what the voice reads. About {words_wanted} words.
  sections    one object per beat plus hook and cta:
              {{"label": ..., "narration": ..., "broll": "2-4 word visual", "overlay": "on-screen
              text or empty"}}
  {short_key}
"""
    knowledge = " ".join(str(x or "") for x in (project.topic, research.get("title"),
                                                research.get("knowledge_gap")))
    minimum = min(400, max(25, int(words_wanted * 0.5)))
    data: dict = {}
    narration = ""
    for attempt in range(2):
        ask = prompt if attempt == 0 else (
            prompt + f"\nYour previous answer had only {len(narration.split())} words of "
                     f"narration. Write the full narration this time: about {words_wanted} "
                     f"words, as one continuous text in the narration key.")
        data = llm.complete_json(ask, max_tokens=8000 if not short else 2000,
                                 channel="youtube", knowledge=knowledge, task="video")
        narration = _narration_of(data)
        if len(narration.split()) >= minimum:
            break
    if len(narration.split()) < minimum:
        raise StageBlocked(
            f"The script stage produced {len(narration.split())} words of narration twice; a "
            f"{length['label']} video needs about {words_wanted}. Re-run it, or simplify the "
            f"topic (a pasted outline works better in the 'Full script' or 'Direction' box).")
    narration = _with_brand_line(project, narration)
    data["narration"] = narration
    if short or not str(data.get("short_hook") or "").strip():
        data["short_hook"] = narration if short else " ".join(narration.split()[:130])
    words = len(narration.split())
    return {"script": data, "estimated_minutes": round(words / WORDS_PER_MINUTE, 1)}, {}


_SOCIAL_CTA = re.compile(r"\b(follow|subscribe|like and share|hit the bell|smash)\b", re.I)


def _norm_sentence(text) -> str:
    return re.sub(r"[^a-z0-9 ]", "", " ".join(str(text or "").lower().split()))


def _with_brand_line(project: Project, narration: str) -> str:
    """Place the approved advertisement segment after the news narration.

    A news-derived project carries `artefacts["brand_promotion"]`, whose `segment` is the
    transition, the advertisement and the call to action, in that order and in approved words.
    The promotion only counts if it is *spoken*: the voiceover reads this narration and the
    captions are built from the same words, so placing it here is what makes it reach the audio
    and the caption file rather than sitting in the metadata.

    The model was told not to mention VyomQuant itself; any sentence that does anyway is
    removed, so the film has one advertisement, in one place, after the news -- never a stray
    mention in the hook. The compliance stage then appends the spoken ASCI disclosure after it.
    """
    promo = (project.artefacts.get("brand_promotion") or {})
    segment = str(promo.get("segment") or promo.get("narration_line") or "").strip()
    if not segment:
        return narration
    from . import brand_promotion
    name = brand_promotion.brand_name().lower()
    site = brand_promotion.site_label().lower()
    text = (narration or "").replace(segment, " ")
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(text.split()))
    # The approved transition and CTA are part of the segment; a copy the model wrote anyway
    # (seen in production: the transition spoken twice) is removed, as is a social CTA.
    approved = {_norm_sentence(promo.get(k)) for k in ("transition_line", "cta_line")}
    kept = [x for x in sentences if x and name not in x.lower() and site not in x.lower()
            and _norm_sentence(x) not in approved and not _SOCIAL_CTA.search(x)]
    return (" ".join(kept).rstrip() + " " + segment).strip()


# ---------------- pasted script ----------------

def _first_line_title(script: str) -> str:
    line = next((ln.strip(" #*\t") for ln in script.splitlines() if ln.strip()), "")
    return line[:120]


def _research_from_script(project: Project) -> tuple[dict, dict]:
    """No research for a pasted script: the script is the source. The artefact records the
    title and the operator's direction so later stages (SEO, B-roll) have the same inputs."""
    script = project.artefacts["user_script"]
    title = project.topic or _first_line_title(script)
    return {"research": {"topic": title, "title": title, "source": "pasted script",
                         "direction": project.artefacts.get("direction") or "",
                         "facts": [], "beats": [], "audience": "",
                         "knowledge_gap": ""}}, {}


def _script_from_paste(project: Project) -> tuple[dict, dict]:
    """Narrate the pasted script word for word; ask the model only to cut it into sections
    with B-roll cues and to pick the Short's 45-55 seconds from it.

    The narration is never taken from the model. If the structuring call fails or returns
    sections that do not cover the script, the script is narrated as one section rather than
    rewritten: the operator's words are the contract."""
    from . import llm

    script = project.artefacts["user_script"].strip()
    direction = project.artefacts.get("direction") or ""
    title = (project.artefacts.get("research") or {}).get("title") or project.topic
    sections: list[dict] = []
    short_hook = ""
    usage: dict = {}
    try:
        data = llm.complete_json(f"""This is the operator's finished script for a VyomQuant
video. Do NOT rewrite, shorten or add to it.

TITLE: {title}
OPERATOR'S DIRECTION (tone, visuals, audience): {direction or "none"}

SCRIPT:
{script[:40000]}

Split it into 5-12 consecutive sections that together contain the whole script verbatim.
JSON keys:
  sections   list of {{"label": short section name, "narration": the exact text of that part,
             "broll": "2-4 word visual for stock footage", "overlay": "on-screen text or empty"}}
  short_hook a 45-55 second excerpt for the vertical Short, copied from the script (you may join
             two adjacent sentences), ending on "the full breakdown is on the channel"
""", max_tokens=8000, channel="youtube", knowledge=f"{title} {direction}", task="video")
        sections = [x for x in (data.get("sections") or []) if isinstance(x, dict)
                    and str(x.get("narration") or "").strip()]
        short_hook = str(data.get("short_hook") or "").strip()
    except Exception as exc:  # noqa: BLE001 - structuring is a convenience, not a dependency
        log.warning("structuring pasted script for project %s failed: %s", project.id, exc)
    covered = sum(len(str(x["narration"]).split()) for x in sections)
    if not sections or covered < 0.8 * len(script.split()):
        sections = [{"label": "script", "narration": script, "broll": title[:40] or "trading",
                     "overlay": ""}]
    if not short_hook:
        short_hook = " ".join(script.split()[:130])
    words = len(script.split())
    return {"script": {"narration": script, "sections": sections, "short_hook": short_hook,
                       "source": "pasted"},
            "estimated_minutes": round(words / WORDS_PER_MINUTE, 1)}, usage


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

@jobs.handler("video_storyboard")
def stage_storyboard(job: dict) -> dict:
    return _run_stage("storyboard", job, _storyboard)


def _storyboard(project: Project) -> tuple[dict, dict]:
    """Scenes and their on-screen design: one Grok call (storyboard.build). Projects made
    before the storyboard engine pass straight through to the voiceover."""
    from . import storyboard
    if storyboard.engine_of(project.artefacts) != storyboard.ENGINE:
        return {}, {}
    return storyboard.build(project)


@jobs.handler("video_voiceover")
def stage_voiceover(job: dict) -> dict:
    return _run_stage("voiceover", job, _voiceover)


def _voiceover(project: Project) -> tuple[dict, dict]:
    from . import storyboard
    if storyboard.engine_of(project.artefacts) == storyboard.ENGINE:
        return storyboard.voice(project)
    return _voiceover_classic(project)


def _voiceover_classic(project: Project) -> tuple[dict, dict]:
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
    # Recorded against the `tts` provider, which was in the cost vocabulary with nothing writing
    # it. With the shipped edge-tts voice there is no rate configured and the estimate is None,
    # so the dashboard reads "unknown" rather than claiming either a charge or a saving. A
    # deployment that registers a paid speech provider sets the rate and the line appears.
    #
    # Imported inside the function: `creative` imports this
    # module, so a module-level import would close the cycle. A failure to record usage must
    # cost the ledger row and not the voiceover that has already been synthesised and stored.
    try:
        from . import creative
        spoken = len(narration) + len(short_hook)
        creative.record_voice_usage(
            org_id=project.org_id, campaign_id=project.id, characters=spoken,
            provider_name=(voice_provider().name if voice_provider() else VOICE_PROVIDER),
            seconds=(out.get("voiceover") or {}).get("duration_s"))
    except Exception:  # noqa: BLE001 - see above
        log.exception("could not record voice usage for project %s", project.id)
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


def _load_providers() -> None:
    """Import the optional provider modules so they register themselves."""
    try:
        from . import voxcpm  # noqa: F401
    except Exception:  # noqa: BLE001 - an optional provider must not break the default one
        log.exception("could not load the voxcpm voice provider")


def voice_provider() -> VoiceProvider | None:
    """The configured provider, or None when `VIDEO_VOICE_PROVIDER` names an unknown one.

    None rather than a silent fallback to edge-tts. A deployment that asked for a paid provider
    and got the free one would produce a campaign in the wrong voice and no error to explain
    it, which is worse than refusing the stage with the variable named.
    """
    name = _provider_name()
    if name not in VOICE_PROVIDERS:
        _load_providers()
    return VOICE_PROVIDERS.get(name)


def _provider_name() -> str:
    """The setting as it is now (the Setup page can change it without a restart), else the
    value this module was imported with."""
    return os.getenv("VIDEO_VOICE_PROVIDER", "").strip().lower() or VOICE_PROVIDER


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
    provider.synthesise(text, destination, voice=tts_voice(), rate=rate or TTS_RATE)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError(f"{provider.name} produced no audio.")
    return destination


# ---------------- stage 5: b-roll ----------------

@jobs.handler("video_broll")
def stage_broll(job: dict) -> dict:
    return _run_stage("broll", job, _broll)


def _visual_source(project: Project) -> str:
    """Which footage this (classic-engine) project's visual track is built from.

    Read from the project's own artefacts first so one campaign can differ from the default,
    then from `VIDEO_VISUAL_SOURCE`. 'mixed' is the default because it is the only one that
    cannot fail for want of material: Veo scenes lead, and Pexels fills whatever the storyboard
    did not cover.
    """
    chosen = str(project.artefacts.get("visual_source")
                 or os.getenv("VIDEO_VISUAL_SOURCE", "mixed")).strip().lower()
    if chosen in ("veo", "pexels"):      # retired sources: Veo (paid) and Pexels (API closed)
        chosen = "mixed"
    return chosen if chosen in ("creative", "mixed") else "mixed"


def _creative_clips(project: Project) -> list[dict]:
    """OBS recordings, Veo scenes and Vizard clips stored for this campaign, in cut order.

    Imported inside the function: `creative` imports this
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

    from . import storyboard
    if storyboard.engine_of(project.artefacts) == storyboard.ENGINE:
        # Each scene brings its own picture (motion graphics, a product page, or a stock clip
        # chosen in the storyboard); they are made per scene in the render stage, where the
        # scene cache can skip the ones that have not changed.
        return {"broll": {"clips": [], "note": "Scenes are rendered per scene."}}, {}

    source = _visual_source(project)
    # 'creative' collects every creative provider's output -- OBS recordings first as real
    # product footage, then Veo scenes, then Vizard clips. 'veo' keeps its original narrower
    # meaning so an existing project's behaviour does not change under it, and 'mixed' prefers
    # the wider set because an OBS recording of the real product is better footage than stock.
    if source == "creative":
        generated = _creative_clips(project)
    elif source == "mixed":
        generated = _creative_clips(project)
    else:
        generated = []

    if source == "creative":
        if not generated:
            raise StageBlocked(
                "This project is set to use generated or recorded footage only, and none has "
                "been stored for it yet. Record the product "
                "at /admin/creative/obs, or switch the project's visual source to mixed.")
        return {"broll": {"clips": generated, "source": source,
                          "note": f"{len(generated)} {source} clip(s)."}}, {}

    # Stock footage is Pixabay's free API now (Pexels closed its API to new keys).
    key = os.getenv("PIXABAY_API_KEY", "").strip()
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
                                      f"PIXABAY_API_KEY is not set, so no stock footage "
                                      f"was added."}}, {}
        return {"broll": {"clips": [], "note": f"PIXABAY_API_KEY is not set; the render "
                                               f"will use a plain background."}}, {}

    # Generated scenes lead. They were written for this campaign's beats and were paid for;
    # stock footage extends the track when the storyboard is shorter than the narration.
    clips: list[dict] = list(generated)
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        def fetch(index: int, query: str):
            try:
                from . import storyboard
                url = storyboard.pixabay_pick(storyboard.trading_query(query), key)
                if not url:
                    return None, query
                local = Path(tmp) / f"clip{index:02d}.mp4"
                request = urllib.request.Request(url, headers={"User-Agent": "VyomQuant-GrowthOS/1.0"})
                with urllib.request.urlopen(request, timeout=120) as response, local.open("wb") as fh:
                    shutil.copyfileobj(response, fh, length=1024 * 1024)
                stored = storage.save_path(local, org_id=project.org_id, kind="broll",
                                           filename=f"project-{project.id}-{index:02d}.mp4")
                return {"key": stored.key, "query": query, "bytes": stored.bytes}, None
            except (urllib.error.URLError, TimeoutError, storage.StorageError, OSError) as exc:
                # One unavailable clip must not cost the others, and must not cost the stage.
                return None, f"{query}: {type(exc).__name__}"

        # Downloads in parallel (network-bound), results kept in narrative order.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(queries)))) as pool:
            results = list(pool.map(lambda pair: fetch(*pair), enumerate(queries)))
        for clip, failure in results:
            if clip:
                clips.append(clip)
            elif failure:
                failures.append(failure)

    parts = []
    if generated:
        parts.append(f"{len(generated)} Veo scene(s)")
    parts.append(f"{len(clips) - len(generated)} stock clip(s)")
    if failures:
        parts.append(f"{len(failures)} of {len(queries)} searches returned nothing")
    return {"broll": {"clips": clips, "note": "; ".join(parts) + ".",
                      "source": "mixed" if generated else "pixabay",
                      "failed": failures[:20]}}, {}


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


# ---------------- branding, overlays and the music bed ----------------
#
# WHY THIS EXISTS, AND WHY IT IS A COMPLIANCE CONTROL RATHER THAN DECORATION.
#
# `veo.prompt_problems()` stops Veo being *asked* to invent product interfaces, readable text,
# balances, win rates or testimonials. That is the negative half of the rule. The positive half
# is this module: the things a VyomQuant advertisement must actually carry -- the logo, the call
# to action, and above all the ASCI crypto-risk disclaimer -- have to be put on screen by
# something, and generated footage cannot be trusted to carry them.
#
# Until this existed the disclaimer reached the published *caption* (compliance.check appends
# it, publishing stores it) and never appeared in the video. A viewer who sees the frames
# without the caption -- which is every autoplay surface -- saw a crypto advertisement with no
# risk disclosure at all. That is the gap this closes.
#
# THE DISCLAIMER TEXT IS IMPORTED, NEVER RETYPED. `compliance.ASCI_FULL` and `ASCI_SHORT` are
# the single source, so a change to the rule set reaches the video without anyone remembering
# this file. Retyping it here would be a second copy of a legal sentence, which is exactly the
# kind of drift that makes the gate meaningless.
#
# EVERY OVERLAY DEGRADES RATHER THAN FAILS. A missing font, a missing logo asset or a missing
# music track costs that one overlay and is logged; it never fails a render that has already
# paid for a script, a voiceover and generation. The one exception is the disclaimer: when
# `VIDEO_DISCLAIMER_IN_VIDEO` is true and the font is missing, the render is *blocked*, because
# silently shipping a crypto advertisement without its disclosure is worse than not shipping.
#
# TEXT IS PASSED BY FILE, NOT BY STRING. `drawtext=textfile=` avoids escaping entirely. The
# alternative -- interpolating into `text=` -- means escaping colons, commas, backslashes,
# percent signs and apostrophes, and a CTA containing an apostrophe would otherwise produce a
# filter-graph syntax error at render time rather than a visible mistake at review time.

#: Candidate font files, in preference order. DejaVu ships with `fonts-dejavu-core`, which
#: `Dockerfile.worker` installs; the rest are fallbacks for a differently-built host.
_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)

#: Where a logo sits. Expressions, not pixel pairs, so one choice works at both geometries.
_LOGO_POSITIONS = {
    "top-right": "W-w-{m}:{m}",
    "top-left": "{m}:{m}",
    "bottom-right": "W-w-{m}:H-h-{m}",
    "bottom-left": "{m}:H-h-{m}",
}

#: xfade transition names this adapter offers. A closed set: an unknown name is a filter-graph
#: error at render time, and the operator would read it as a broken renderer.
_TRANSITIONS = frozenset({
    "fade", "wipeleft", "wiperight", "wipeup", "wipedown", "slideleft", "slideright",
    "dissolve", "smoothleft", "smoothright", "circleopen", "circleclose", "fadeblack",
    "fadewhite", "radial", "pixelize",
})


def find_font() -> str:
    """A usable font file for `drawtext`, or "" when the host has none.

    Searched rather than configured-only, because the path differs per base image and an
    operator should not have to know it. `VIDEO_BRAND_FONT` overrides when they do.
    """
    configured = os.getenv("VIDEO_BRAND_FONT", "").strip()
    if configured:
        return configured if Path(configured).is_file() else ""
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return ""


def font_available() -> tuple[bool, str]:
    path = find_font()
    if path:
        return True, path
    return False, ("No TrueType font found, so text overlays (call to action, risk disclaimer) "
                   "cannot be drawn. Install fonts-dejavu-core on the render host, or set "
                   "VIDEO_BRAND_FONT to a .ttf path.")


@dataclass(frozen=True, slots=True)
class Brand:
    """Everything the overlay stage needs. Read from the environment, never hardcoded.

    Colours are FFmpeg colour strings (`0xRRGGBB`), which is also what `_visual_track` already
    uses for the plain background, so the fallback background and the brand share one notion of
    the house colour.
    """

    primary: str
    accent: str
    text_colour: str
    font: str
    logo_asset_id: int | None
    logo_position: str
    logo_height_pct: int
    margin: int
    cta_template: str
    cta_url: str
    music_asset_id: int | None
    music_volume: float
    subtitle_font_size: int
    subtitle_outline: int
    transition: str
    transition_seconds: float
    disclaimer_in_video: bool

    @property
    def cta(self) -> str:
        """The call to action, with the public URL substituted. Empty disables the overlay."""
        template = (self.cta_template or "").strip()
        if not template:
            return ""
        return template.replace("{url}", self.cta_url).strip()

    def logo_overlay_xy(self) -> str:
        shape = _LOGO_POSITIONS.get(self.logo_position, _LOGO_POSITIONS["top-right"])
        return shape.format(m=self.margin)


def _int_env(name: str, default: int, *, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, str(default)).strip() or default)))
    except ValueError:
        return default


def _asset_id_env(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def brand() -> Brand:
    """The configured brand kit. Every field has a working default, so an unconfigured
    deployment still renders -- with the house colour, no logo and no music, but with the
    disclaimer, which is the field that is not optional."""
    transition = os.getenv("VIDEO_TRANSITION", "fade").strip().lower()
    try:
        volume = float(os.getenv("VIDEO_MUSIC_VOLUME", "0.18").strip() or 0.18)
    except ValueError:
        volume = 0.18
    try:
        seconds = float(os.getenv("VIDEO_TRANSITION_SECONDS", "0.5").strip() or 0.5)
    except ValueError:
        seconds = 0.5
    return Brand(
        primary=os.getenv("VIDEO_BRAND_PRIMARY", "0x0A1628").strip() or "0x0A1628",
        accent=os.getenv("VIDEO_BRAND_ACCENT", "0x1E6FD9").strip() or "0x1E6FD9",
        text_colour=os.getenv("VIDEO_BRAND_TEXT", "0xFFFFFF").strip() or "0xFFFFFF",
        font=find_font(),
        logo_asset_id=_asset_id_env("VIDEO_BRAND_LOGO_ASSET_ID"),
        logo_position=os.getenv("VIDEO_BRAND_LOGO_POSITION", "top-right").strip().lower(),
        logo_height_pct=_int_env("VIDEO_BRAND_LOGO_HEIGHT_PCT", 8, low=2, high=25),
        margin=_int_env("VIDEO_BRAND_MARGIN", 24, low=0, high=200),
        cta_template=os.getenv("VIDEO_CTA_TEMPLATE", "Start free at {url}"),
        cta_url=os.getenv("APP_URL", "https://vyomquant.in").replace("https://", "")
                   .replace("http://", "").rstrip("/"),
        music_asset_id=_asset_id_env("VIDEO_MUSIC_ASSET_ID"),
        # Clamped well below the narration. A music bed that competes with the voice is a
        # worse video than no music, and 1.0 would bury it.
        music_volume=max(0.0, min(0.6, volume)),
        subtitle_font_size=_int_env("VIDEO_SUBTITLE_FONT_SIZE", 16, low=8, high=48),
        subtitle_outline=_int_env("VIDEO_SUBTITLE_OUTLINE", 2, low=0, high=6),
        transition=transition if transition in _TRANSITIONS else "fade",
        transition_seconds=max(0.0, min(2.0, seconds)),
        disclaimer_in_video=os.getenv("VIDEO_DISCLAIMER_IN_VIDEO", "true").strip().lower()
                            not in ("0", "false", "no", "off"),
    )


def disclaimer_for(size: tuple[int, int]) -> str:
    """The ASCI risk disclosure to burn in, imported from the compliance module.

    The short form goes on the vertical cut. Not a style choice: the full sentence at a legible
    size wraps to four lines on a 1080-wide frame and covers a third of it, and an unreadable
    disclaimer is not a disclosure. `compliance.ASCI_SHORT` exists for exactly this and is the
    same text the gate accepts in an X post.
    """
    width, height = size
    return compliance.ASCI_SHORT if height > width else compliance.ASCI_FULL


def _escape_filter_path(path: Path | str) -> str:
    """Escape a path for FFmpeg's own filter parser.

    A Windows drive colon or a comma in a temporary directory name is filter syntax, not text.
    The existing subtitle burn-in does the same thing; this is that logic, named.
    """
    return str(path).replace("\\", "/").replace(":", r"\:").replace(",", r"\,")


def _write_text(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def _drawtext(textfile: Path, *, font: str, size: int, colour: str, box: str,
              y_expr: str, margin: int) -> str:
    """One `drawtext` clause reading its text from a file.

    `textfile` rather than `text` so no caller has to escape anything -- see the section
    docstring. The box is not cosmetic either: white text on unknown generated footage is
    sometimes invisible, and a disclaimer that cannot be read has not been shown.
    """
    return (f"drawtext=fontfile={_escape_filter_path(font)}"
            f":textfile={_escape_filter_path(textfile)}"
            f":fontcolor={colour}:fontsize={size}"
            f":x=(w-text_w)/2:y={y_expr}"
            f":box=1:boxcolor={box}:boxborderw={max(4, margin // 3)}")


def _visual_track(clip_paths: list[Path], seconds: float, size: tuple[int, int],
                  destination: Path, brand_kit: "Brand | None" = None,
                  intermediate: bool = False) -> Path:
    """Build a silent visual track of exactly `seconds` at `size`.

    Each source is scaled to cover the frame and centre-cropped, which is what makes a landscape
    source usable in a 9:16 frame without letterboxing -- the notebook's `crop` then `resize`,
    expressed as one filter chain so FFmpeg does it in a single pass.

    With no clips at all this produces the plain background. That is not a degraded special case
    to apologise for: it is the branch that keeps a missing stock-footage key from costing a
    render.
    """
    width, height = size
    kit = brand_kit if brand_kit is not None else brand()
    codec = INTERMEDIATE if intermediate else _final_codec()
    if not clip_paths:
        _run_ffmpeg(["-f", "lavfi", "-i",
                     f"color=c={kit.primary}:s={width}x{height}:r={FPS}:d={seconds:.3f}",
                     *codec, str(destination)])
        return destination

    # Each clip takes an equal share, capped at 18 seconds so a long clip does not hold the
    # frame for a third of the video, and floored at 3 so a 40-clip project does not strobe.
    per_clip = max(3.0, min(18.0, seconds / len(clip_paths)))
    needed = max(1, math.ceil(seconds / per_clip))
    # Cycle the clips when there are fewer than the slots need. Reusing footage is visible and
    # acceptable; a video that stops before the narration does is not.
    ordered = [clip_paths[i % len(clip_paths)] for i in range(needed)]

    # Transitions need every slot to be comfortably longer than the overlap, and need at least
    # two slots to transition between. Below that the cross-fade is skipped rather than
    # attempted: xfade with a duration close to the clip length produces a muddy dissolve with
    # no clip visible in between, which looks like a bug rather than a style.
    overlap = kit.transition_seconds
    use_xfade = len(ordered) >= 2 and overlap > 0 and per_clip > overlap * 2.5
    if use_xfade:
        # Each overlap eats `overlap` seconds of total runtime, so the per-slot length has to
        # grow to keep the track exactly as long as the narration:
        #     total = n*L - (n-1)*overlap  =>  L = (total + (n-1)*overlap) / n
        # Getting this wrong is not cosmetic -- `_mux` uses `-shortest`, so a track that came
        # out short would silently truncate the voiceover.
        per_clip = (seconds + (len(ordered) - 1) * overlap) / len(ordered)

    args: list[str] = []
    for path in ordered:
        # Read only the slice that is used: a 40-second stock clip in a 9-second slot was
        # otherwise decoded to the end and thrown away.
        args += ["-t", f"{per_clip + 1:.3f}", "-i", str(path)]
    chains = []
    for index in range(len(ordered)):
        chains.append(
            f"[{index}:v]trim=duration={per_clip:.3f},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,fps={FPS},format=yuv420p[v{index}]")

    if use_xfade:
        # Chained pairwise. The k-th overlap starts at (k+1)*(L - overlap) measured on the
        # accumulated left-hand input, which is what keeps the offsets correct as the chain
        # grows rather than drifting by one overlap per join.
        stage = "[v0]"
        for index in range(1, len(ordered)):
            offset = index * (per_clip - overlap)
            label = "[out]" if index == len(ordered) - 1 else f"[x{index}]"
            chains.append(
                f"{stage}[v{index}]xfade=transition={kit.transition}"
                f":duration={overlap:.3f}:offset={offset:.3f}{label}")
            stage = label
        graph = ";".join(chains)
    else:
        concat_inputs = "".join(f"[v{i}]" for i in range(len(ordered)))
        graph = (";".join(chains) + ";" + concat_inputs
                 + f"concat=n={len(ordered)}:v=1:a=0[out]")

    _run_ffmpeg([*args, "-filter_complex", graph, "-map", "[out]",
                 "-t", f"{seconds:.3f}", *codec, str(destination)])
    return destination


def _mux_reencodes(kit: "Brand", logo: Path | None, cta: str, disclaimer: str,
                   burn_in: bool) -> bool:
    """Whether `_mux` will re-encode the video (any overlay), mirroring its own test. When it
    will, the visual track before it is only an intermediate and can be encoded fast."""
    has_logo = logo is not None and Path(logo).is_file()
    has_text = bool(kit.font) and bool(cta or disclaimer)
    return has_logo or has_text or burn_in


def _mux(video: Path, audio: Path, destination: Path, *, subtitles: Path | None = None,
         burn_in: bool = False, brand_kit: "Brand | None" = None,
         logo: Path | None = None, music: Path | None = None,
         cta: str = "", disclaimer: str = "",
         size: tuple[int, int] | None = None) -> Path:
    """Combine the visual track, the narration, the branding and the music into a deliverable.

    `-shortest` so the output ends with whichever track ends first, which after `_visual_track`
    built the video to the audio's length means both. Subtitles are burned in only for the
    vertical cut: a short is watched muted and a soft track would never be switched on, whereas
    the main cut should carry a selectable track so the viewer and the platform decide.
    """
    kit = brand_kit if brand_kit is not None else brand()
    workdir = destination.parent

    args = ["-i", str(video), "-i", str(audio)]
    index = 2                      # 0 = visual track, 1 = narration
    logo_index = music_index = sub_index = None

    if logo is not None and Path(logo).is_file():
        args += ["-i", str(logo)]
        logo_index, index = index, index + 1
    if music is not None and Path(music).is_file():
        args += ["-i", str(music)]
        music_index, index = index, index + 1

    # ---- the video chain ----
    vchain: list[str] = []
    stage = "[0:v]"

    if logo_index is not None:
        height = (size or LANDSCAPE)[1]
        logo_h = max(16, int(height * kit.logo_height_pct / 100))
        # -2 keeps the width even, which H.264 requires; -1 can land on an odd number and the
        # encoder then refuses the whole render.
        vchain.append(f"[{logo_index}:v]scale=-2:{logo_h}[logo]")
        vchain.append(f"{stage}[logo]overlay={kit.logo_overlay_xy()}[vlogo]")
        stage = "[vlogo]"

    text_clauses: list[str] = []
    if kit.font:
        if cta:
            text_clauses.append(_drawtext(
                _write_text(workdir, "cta.txt", cta),
                font=kit.font, size=max(14, int((size or LANDSCAPE)[1] * 0.030)),
                colour=kit.text_colour, box=f"{kit.primary}@0.75",
                y_expr=f"h-th-{kit.margin * 2 + 28}", margin=kit.margin))
        if disclaimer:
            text_clauses.append(_drawtext(
                _write_text(workdir, "disclaimer.txt", disclaimer),
                font=kit.font, size=max(11, int((size or LANDSCAPE)[1] * 0.018)),
                colour="0xDDDDDD", box="black@0.55",
                y_expr=f"h-th-{kit.margin}", margin=kit.margin))
    elif disclaimer and kit.disclaimer_in_video:
        # The one overlay that is not allowed to degrade quietly.
        raise StageBlocked(font_available()[1])

    if burn_in and subtitles is not None:
        text_clauses.append(
            f"subtitles={_escape_filter_path(subtitles)}"
            f":force_style='FontName=DejaVu Sans,Fontsize={kit.subtitle_font_size}"
            f",Outline={kit.subtitle_outline},Alignment=2'")

    if text_clauses:
        vchain.append(f"{stage}" + ",".join(text_clauses) + "[vout]")
        stage = "[vout]"

    # ---- the audio chain ----
    achain: list[str] = []
    audio_label = "1:a:0"
    if music_index is not None and kit.music_volume > 0:
        # `duration=first` ties the mix to the narration, and apad covers a music bed shorter
        # than the voiceover -- without it amix ends early and the tail of the narration plays
        # against silence, which is audible.
        achain.append(f"[{music_index}:a]volume={kit.music_volume},"
                      f"apad,atrim=0:{_probe_duration(audio) or 0:.3f}[bed]")
        achain.append("[1:a][bed]amix=inputs=2:duration=first:dropout_transition=2[aout]")
        audio_label = "[aout]"

    graph = ";".join(vchain + achain)
    maps: list[str] = []
    video_codec: list[str] = []

    if vchain:
        maps += ["-map", stage]
        # Any video filter forces a re-encode; `copy` is kept for the untouched case so a
        # project with no branding pays nothing for the feature existing.
        video_codec = _final_codec()
    else:
        maps += ["-map", "0:v:0"]
        video_codec = ["-c:v", "copy"]

    maps += ["-map", audio_label if audio_label.startswith("[") else audio_label]

    if subtitles is not None and not burn_in:
        args += ["-i", str(subtitles)]
        maps += ["-map", f"{index}:s:0"]
        video_codec += ["-c:s", "mov_text"]

    filter_args = ["-filter_complex", graph] if graph else []
    _run_ffmpeg([*args, *filter_args, *maps, *video_codec, "-c:a", "aac", "-b:a", "160k",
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
    from . import storyboard
    if storyboard.engine_of(project.artefacts) == storyboard.ENGINE:
        return storyboard.render(project)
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
            # The caption text itself, so brand validation can confirm the promotional line
            # really reached the subtitle file rather than inferring it from the narration.
            # Bounded: only what a validator needs to search, not the whole track.
            out["subtitles_text"] = srt_text[:20000]

        # Branding, fetched once and reused by both cuts. Each piece is optional and each
        # failure costs that piece alone -- except the disclaimer, which `_mux` blocks on.
        kit = brand()
        logo_path = _fetch_brand_asset(kit.logo_asset_id, project.org_id,
                                       tmpdir / "logo", ("image",))
        music_path = _fetch_brand_asset(kit.music_asset_id, project.org_id,
                                        tmpdir / "music", ("audio",))
        out["branding"] = {
            "logo": bool(logo_path), "music": bool(music_path),
            "cta": kit.cta, "transition": kit.transition if kit.transition_seconds else "none",
            "font": bool(kit.font),
        }

        main_disclaimer = disclaimer_for(LANDSCAPE) if kit.disclaimer_in_video else ""
        visual = _visual_track(local_clips, duration, LANDSCAPE, tmpdir / "visual.mp4",
                               brand_kit=kit, intermediate=_mux_reencodes(
                                   kit, logo_path, kit.cta, main_disclaimer, False))
        main = _mux(visual, audio, tmpdir / "main.mp4",
                    subtitles=srt_path if srt_text else None, burn_in=False,
                    brand_kit=kit, logo=logo_path, music=music_path, cta=kit.cta,
                    disclaimer=main_disclaimer, size=LANDSCAPE)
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
            short_disclaimer = disclaimer_for(VERTICAL) if kit.disclaimer_in_video else ""
            short_visual = _visual_track(local_clips, short_seconds, VERTICAL,
                                         tmpdir / "short_visual.mp4", brand_kit=kit,
                                         intermediate=_mux_reencodes(
                                             kit, logo_path, kit.cta, short_disclaimer,
                                             bool(short_srt)))
            short = _mux(short_visual, short_audio, tmpdir / "short.mp4",
                         subtitles=short_srt_path if short_srt else None, burn_in=True,
                         brand_kit=kit, logo=logo_path, music=music_path, cta=kit.cta,
                         disclaimer=short_disclaimer, size=VERTICAL)
            short_asset = _store_asset(project, short, kind="video",
                                       filename=f"{_slug(project)}-short.mp4")
            q("UPDATE video_projects SET short_asset_ids = array_append(short_asset_ids, %s) "
              "WHERE id = %s AND NOT (%s = ANY(short_asset_ids))",
              (short_asset["id"], project.id, short_asset["id"]))
            out["short"] = {"asset_id": short_asset["id"],
                            "duration_s": float(short_asset["duration_s"] or 0)}
    return {"render": out}, {}


def _fetch_brand_asset(asset_id: int | None, org_id: int, stem: Path,
                       kinds: tuple[str, ...]) -> Path | None:
    """Pull a brand asset (logo, music bed) out of the existing media library.

    Referenced by `media_assets.id` rather than by a path, so a logo is uploaded through
    `/admin/media` like anything else, is organisation-scoped, and is fetched through
    `storage.fetch_to` -- no second asset store, and no file the operator has to SCP onto the
    render host.

    Returns None rather than raising on every failure mode: a wrong id, a cross-organisation
    id, a deleted object or the wrong kind all cost this one overlay. A render that has already
    paid for a script, a voiceover and generation must not be lost to a missing logo.
    """
    if not asset_id:
        return None
    row = one("""SELECT storage_key, kind, mime FROM media_assets
                  WHERE id = %s AND org_id = %s""", (asset_id, org_id))
    if row is None:
        log.warning("brand asset %s is not in organisation %s's media library",
                    asset_id, org_id)
        return None
    if row["kind"] not in kinds:
        log.warning("brand asset %s is a %s; expected one of %s", asset_id, row["kind"], kinds)
        return None
    try:
        suffix = storage.guess_extension(row["mime"])
        return storage.fetch_to(row["storage_key"], stem.with_suffix(suffix))
    except Exception:  # noqa: BLE001 - see docstring
        log.exception("could not fetch brand asset %s", asset_id)
        return None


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
WHAT IT TEACHES: {research.get('knowledge_gap') or (script.get('narration') or '')[:1500]}
OPERATOR'S DIRECTION: {project.artefacts.get('direction') or 'none'}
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
""", max_tokens=2500, channel="youtube",
       knowledge=f"{project.topic or ''} {research.get('title') or ''}", task="video")

    description = (data.get("description") or "").strip()
    if chapters:
        description += "\n\nChapters\n" + "\n".join(chapters)
    # A news-derived video's description must carry the approved product CTA and destination
    # (Part 10.7). Appended after the chapters so the hook and the chapter list keep their
    # positions, and only when the model has not already written the brand in.
    promo_block = str((project.artefacts.get("brand_promotion") or {})
                      .get("description_block") or "").strip()
    if promo_block:
        from . import brand_promotion
        if brand_promotion.site_label().lower() not in description.lower():
            description += "\n\n" + promo_block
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
    # This stage AND every stage after it: `_advance` queues the next stage under the same
    # key, so a finished job left holding a later stage's key would swallow the re-run there
    # and the project would stop halfway.
    later = STAGES[STAGES.index(stage):]
    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key = ANY(%s) AND status IN ('done', 'failed', 'cancelled')""",
      ([f"video:{project_id}:{s}" for s in later],))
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
