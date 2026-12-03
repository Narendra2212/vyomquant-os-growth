"""Free clip extraction on our own hardware: transcribe, pick highlights, cut with FFmpeg.

WHY THIS EXISTS BESIDE VIZARD RATHER THAN INSTEAD OF IT.

Vizard is good and it is metered: every submission spends account minutes whether or not the
clips are usable. That is the right trade for a launch video and the wrong one for working
through a back catalogue of screen recordings, where most of what comes out will be discarded.
So this is a second clipping provider that costs nothing per clip and runs on hardware the
project already pays for.

It is deliberately *not* a second clipping system. `vizard_projects.provider` already exists as
a column with a default rather than a CHECK, and `vizard_clips` already hangs off it, so a local
run is the same row shape, the same statuses, the same clip table and the same
`/admin/creative/vizard` listing. Nothing downstream can tell the difference, which is what
makes a clip from here publishable through the path a Vizard clip already takes.

WHAT IT DOES NOT DO, SO NOBODY EXPECTS IT TO.

It is not as good as Vizard. Vizard scores virality against a model trained on short-form
performance; this scores *speech* with a handful of measurable heuristics. It will find the
dense, quotable passages of a talk and it will miss a joke. The honest claim is "a reasonable
first pass over material you would otherwise never clip", and the UI says that rather than
implying parity.

No language model is called, by choice. The user asked for a free option, and a per-clip model
call to write titles would make it not free. Titles are the opening sentence of the window,
which is accurate rather than clever.

WHY THE TRANSCRIBER IS BEHIND A SEAM.

`register_asr()` and `transcribe()` exist so the speech-to-text step can be swapped and, more
importantly, so the part of this module worth testing is testable without a 1.5 GB model
download. The selection heuristic is a pure function over timed segments; whether those segments
came from faster-whisper, whisper.cpp or a fixture is irrelevant to it, and that is where the
decisions live.

The default implementation is faster-whisper (CTranslate2), chosen because it has CPU builds for
AArch64 -- the production host is a t4g.medium, which is ARM64 -- and because it needs no API key
and no network at inference time. It is imported lazily inside the function, so the API image
does not need it and `ready()` reports its absence rather than raising at submission time.

WORKER-ONLY, AND OFF BY DEFAULT.

Transcription is minutes of CPU and cutting is FFmpeg. Both belong on the media worker, which is
the host that has FFmpeg, and neither may run on the 2 GB web host. `LOCALCLIP_ENABLED` defaults
to false so installing this changes nothing.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import video

log = logging.getLogger(__name__)

#: Output geometry per aspect ratio, using the same vocabulary `vizard` reports so a clip from
#: either provider describes its shape the same way.
ASPECTS: dict[str, tuple[int, int]] = {
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
    "16:9": (1920, 1080),
}

DEFAULT_ASPECT = "9:16"

#: Sentence-final punctuation. A window that ends on one of these is a window that ends on a
#: finished thought, which is the single biggest difference between a clip that reads as edited
#: and one that reads as truncated.
_TERMINAL = (".", "!", "?", "\u3002", "\uff01", "\uff1f")

#: Openers that tend to start a watchable clip: a direct address, a question, or a claim the
#: viewer can disagree with. Matched case-insensitively against the first words of a window.
#: A heuristic, and a short one on purpose -- a long list of magic words would be a model with
#: extra steps and no training data.
_HOOK_WORDS = frozenset({
    "you", "your", "stop", "never", "always", "why", "how", "what", "most", "nobody",
    "everyone", "here", "this", "the", "if", "when", "there", "look", "listen", "imagine",
})


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _int_env(name: str, default: int, *, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(_env(name, str(default)))))
    except ValueError:
        return default


def enabled() -> bool:
    """Whether local clipping may be attempted. False by default; see the module docstring."""
    return _flag("LOCALCLIP_ENABLED", False)


def model_name() -> str:
    """Which faster-whisper model to load.

    `base` by default rather than `small` or larger: on a 4 GB ARM64 worker the larger models
    swap, and a transcript good enough to locate dense passages does not need the accuracy that
    buys. An operator with a bigger worker raises it.
    """
    return _env("LOCALCLIP_MODEL", "base")


def target_seconds() -> int:
    """How long a clip should aim to be. 45s by default: inside every platform's short-form
    treatment and long enough to carry one complete idea."""
    return _int_env("LOCALCLIP_TARGET_SECONDS", 45, low=10, high=180)


def min_seconds() -> int:
    return _int_env("LOCALCLIP_MIN_SECONDS", 18, low=5, high=120)


def max_clips() -> int:
    return _int_env("LOCALCLIP_MAX_CLIPS", 6, low=1, high=30)


def max_source_seconds() -> int:
    """Longest source this will accept.

    A ceiling rather than no ceiling, because transcription is roughly real-time on a small CPU
    and a three-hour recording would hold the worker for the afternoon. Refusing at submission
    is kinder than a job that looks stuck.
    """
    return _int_env("LOCALCLIP_MAX_SOURCE_SECONDS", 5400, low=60, high=86400)


def asr_available() -> tuple[bool, str]:
    """Whether a speech-to-text backend can run here.

    Imported inside the function on purpose: the API image does not install faster-whisper, and
    this has to report that rather than raise an ImportError when somebody opens a page.
    """
    if _ASR is not _faster_whisper_transcribe:
        return True, "a transcriber has been registered by the application"
    try:
        import faster_whisper  # noqa: F401
    except Exception as exc:                                     # noqa: BLE001
        return False, (f"faster-whisper is not installed on this host "
                       f"({type(exc).__name__}). It is a worker-only dependency; local "
                       f"clipping runs on the media worker, not on the web host.")
    return True, f"faster-whisper, model {model_name()}"


def ready() -> tuple[bool, list[str]]:
    """Whether a local clipping run would be attempted, and everything missing when not."""
    problems: list[str] = []
    if not enabled():
        problems.append("Local clipping is switched off. Set LOCALCLIP_ENABLED=true on the "
                        "media worker to use it.")
    ffmpeg_ok, ffmpeg_why = video.ffmpeg_available()
    if not ffmpeg_ok:
        problems.append(f"FFmpeg is not available on this host: {ffmpeg_why}")
    asr_ok, asr_why = asr_available()
    if not asr_ok:
        problems.append(asr_why)
    return (not problems), problems


# ---------------------------------------------------------------------------------------------
# the transcript
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Segment:
    """One timed run of speech. The unit the selection heuristic works in.

    Frozen because the selector reads it repeatedly and must not be able to edit history.
    """

    start: float
    end: float
    text: str

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def words(self) -> int:
        return len(self.text.split())

    @property
    def ends_a_sentence(self) -> bool:
        return self.text.strip().endswith(_TERMINAL)


@dataclass(frozen=True, slots=True)
class Highlight:
    """One proposed clip: where it starts, where it ends, what to call it, and why it scored.

    `reason` is carried through to `vizard_clips.captions_metadata` so an operator looking at a
    clip can see what the selector liked about it. A score with no explanation is a number
    nobody can act on.
    """

    start: float
    end: float
    title: str
    text: str
    score: float
    reason: str

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


def _faster_whisper_transcribe(path: Path, *, model: str | None = None) -> list[Segment]:
    """Default transcriber. Imported lazily; see `asr_available`.

    `vad_filter` on, because a screen recording usually opens with silence and VAD stops the
    model hallucinating words into it -- a well-known failure of Whisper-family models on
    leading silence, and one that would put an invented sentence at the top of a clip.
    """
    from faster_whisper import WhisperModel

    device = _env("LOCALCLIP_DEVICE", "cpu")
    compute = _env("LOCALCLIP_COMPUTE_TYPE", "int8")
    whisper = WhisperModel(model or model_name(), device=device, compute_type=compute)
    segments, _info = whisper.transcribe(str(path), vad_filter=True,
                                         language=_env("LOCALCLIP_LANGUAGE") or None)
    out: list[Segment] = []
    for seg in segments:
        text = (getattr(seg, "text", "") or "").strip()
        if text:
            out.append(Segment(float(seg.start), float(seg.end), text))
    return out


#: The active transcriber. Swapped by `register_asr`, which is what lets the selection heuristic
#: be tested against fixtures instead of against a model download.
_ASR = _faster_whisper_transcribe


def register_asr(fn):
    """Replace the speech-to-text backend. Returns the previous one so a caller can restore it."""
    global _ASR
    previous, _ASR = _ASR, fn
    return previous


def transcribe(path: Path, **kwargs) -> list[Segment]:
    return list(_ASR(path, **kwargs))


# ---------------------------------------------------------------------------------------------
# selection: the part that makes or breaks this feature
# ---------------------------------------------------------------------------------------------

def _hook_strength(text: str) -> float:
    """How much the opening of a window looks like the opening of a watchable clip.

    Three measurable things, and nothing that pretends to be taste:
      * a question mark invites an answer;
      * a number is a concrete claim rather than a vague one;
      * a direct-address or contrarian opener addresses the viewer instead of continuing a
        thought they did not hear.
    """
    opening = text.strip()
    if not opening:
        return 0.0
    score = 0.0
    if "?" in opening[:120]:
        score += 0.4
    if re.search(r"\d", opening[:120]):
        score += 0.3
    first = re.sub(r"[^a-z\s]", "", opening[:60].lower()).split()
    if first and first[0] in _HOOK_WORDS:
        score += 0.3
    return min(1.0, score)


def _density(words: int, seconds: float) -> float:
    """Words per second, normalised against ordinary speech.

    Normalised rather than raw so it can be weighed against the other components. Around 2.5
    words a second is unhurried conversational English; the clamp means a fast passage scores
    well without a single auctioneer sentence dominating the whole selection.
    """
    if seconds <= 0:
        return 0.0
    return min(1.0, (words / seconds) / 2.5)


def score_window(window: list[Segment], *, target: int) -> tuple[float, str]:
    """Score one candidate window and say why, in a sentence an operator can read.

    Weights are stated here rather than tuned invisibly: speech density is the strongest signal
    that something is being *said* rather than clicked through, the hook decides whether anyone
    watches past two seconds, and completeness is what stops a clip ending mid-word.
    """
    if not window:
        return 0.0, "empty"
    seconds = window[-1].end - window[0].start
    words = sum(s.words for s in window)
    density = _density(words, seconds)
    hook = _hook_strength(window[0].text)
    complete = 1.0 if window[-1].ends_a_sentence else 0.0
    # How close the window is to the requested length, as a 0..1 penalty-free factor. A clip at
    # half the target is worse than one a few seconds over.
    fit = 1.0 - min(1.0, abs(seconds - target) / max(1, target))
    score = (0.40 * density) + (0.25 * hook) + (0.20 * fit) + (0.15 * complete)
    reason = (f"{words} words in {seconds:.0f}s (density {density:.2f}), "
              f"hook {hook:.2f}, {'ends on a full sentence' if complete else 'ends mid-thought'}, "
              f"length fit {fit:.2f}")
    return round(score, 4), reason


def _title_from(window: list[Segment], limit: int = 90) -> str:
    """The window's opening sentence, as the clip's title.

    Accurate rather than clever, which is the deal with not calling a language model. Trimmed at
    a sentence end where there is one so the title is not a fragment.
    """
    text = " ".join(s.text.strip() for s in window).strip()
    text = " ".join(text.split())
    if not text:
        return ""
    for mark in (". ", "! ", "? "):
        cut = text.find(mark)
        if 0 < cut <= limit:
            return text[:cut + 1].strip()
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return (text[:cut] if cut > 20 else text[:limit]).strip()


def select_highlights(segments: list[Segment], *, target: int | None = None,
                      minimum: int | None = None, limit: int | None = None) -> list[Highlight]:
    """Choose non-overlapping highlights, best first, then return them in timeline order.

    GREEDY AND NON-OVERLAPPING, which is the whole algorithm: score every window that starts at
    a segment boundary, take the best, discard everything that overlaps it, repeat. Overlapping
    clips would be the same words published twice, and a segment boundary start is what keeps a
    clip from opening mid-sentence.

    Returned in timeline order rather than score order, because that is the order an operator
    reviews a recording in. The score travels with each highlight, so nothing is lost.
    """
    target = target or target_seconds()
    minimum = minimum or min_seconds()
    limit = limit or max_clips()
    if not segments:
        return []

    ordered = sorted(segments, key=lambda s: s.start)
    candidates: list[tuple[float, str, list[Segment]]] = []
    for index in range(len(ordered)):
        window: list[Segment] = []
        for seg in ordered[index:]:
            window.append(seg)
            seconds = window[-1].end - window[0].start
            if seconds >= target:
                break
        seconds = window[-1].end - window[0].start
        if seconds < minimum:
            continue
        score, reason = score_window(window, target=target)
        candidates.append((score, reason, list(window)))

    candidates.sort(key=lambda c: (-c[0], c[2][0].start))
    chosen: list[Highlight] = []
    for score, reason, window in candidates:
        start, end = window[0].start, window[-1].end
        if any(start < h.end and end > h.start for h in chosen):
            continue
        text = " ".join(s.text.strip() for s in window).strip()
        chosen.append(Highlight(start=round(start, 3), end=round(end, 3),
                                title=_title_from(window), text=text,
                                score=score, reason=reason))
        if len(chosen) >= limit:
            break
    return sorted(chosen, key=lambda h: h.start)


# ---------------------------------------------------------------------------------------------
# cutting
# ---------------------------------------------------------------------------------------------

def cut_command(source: Path, destination: Path, highlight: Highlight,
                aspect: str = DEFAULT_ASPECT) -> list[str]:
    """The FFmpeg argument list for one clip. Built separately so it can be asserted on.

    `-ss` before `-i` for a fast seek to the keyframe, then `-t` for the duration. Re-encoded
    rather than stream-copied, for two reasons that both matter: a stream copy can only cut on a
    keyframe, so the clip would start up to several seconds away from the chosen moment, and the
    aspect change needs a filter graph anyway.

    `scale=...:force_original_aspect_ratio=increase` then `crop` is the robust pairing: it fills
    the target box from any source shape and centre-crops the overflow, so a 4:3 screen
    recording and a 21:9 export both produce a correct 1080x1920 without a per-source branch.
    """
    width, height = ASPECTS.get(aspect, ASPECTS[DEFAULT_ASPECT])
    return [
        "-nostdin", "-y",
        "-ss", f"{highlight.start:.3f}",
        "-i", str(source),
        "-t", f"{highlight.seconds:.3f}",
        "-vf", (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1"),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-movflags", "+faststart",
        str(destination),
    ]


def cut(source: Path, destination: Path, highlight: Highlight,
        aspect: str = DEFAULT_ASPECT, *, timeout: int = 1800) -> Path:
    """Cut one clip. Raises whatever FFmpeg said if it fails, through `video._run_ffmpeg`."""
    video._run_ffmpeg(cut_command(source, destination, highlight, aspect), timeout=timeout)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg produced no output for the clip at {highlight.start:.1f}s.")
    return destination


def captions_metadata(highlight: Highlight) -> dict:
    """What gets stored on `vizard_clips.captions_metadata`.

    Deliberately the same keys the Vizard adapter writes -- `title`, `transcript`,
    `viral_score`, `viral_reason` -- so everything downstream, including the clip-to-draft copy
    builder, reads one shape regardless of which provider produced the clip.

    `viral_score` is this selector's own score on the same 0-100 presentation Vizard uses, and
    `viral_reason` says how it was computed. It is not a performance claim about anything, and
    nothing in this application presents it as one.
    """
    return {
        "title": highlight.title,
        "transcript": highlight.text,
        "viral_score": str(int(round(highlight.score * 100))),
        "viral_reason": f"Local heuristic: {highlight.reason}",
        "editor_url": "",
        "selector": "localclip",
    }
