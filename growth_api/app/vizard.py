"""Vizard AI provider adapter: configuration, validation, submission, polling, cost.

The boundary module for one external provider, in the shape `veo.py` and `storage.py` established:
capability probes that *report* rather than raise, a derived request that nothing a caller sends
can subvert, and an error taxonomy the orchestrator can branch on. It holds no database handle,
no FastAPI dependency and no HTML, so every rule in it is testable without a schema or a session
-- and `creative.py`, which owns the rows, the jobs and the dashboard, is the only module that
imports it.

WHAT IS PINNED TO THE PROVIDER'S DOCUMENTATION, AND WHAT THAT COSTS.

The constants below are transcribed from the current Vizard API reference (the `open-api/v1`
surface: `POST /project/create` and `GET /project/query/{projectId}`). They are configuration,
not facts about the world: Vizard changes them, and a surprising refusal from the provider is
more likely a stale constant here than a bug in the caller.

Three of them are load-bearing and easy to get wrong:

**`ext` is required, but only when `videoType` is 1.** The provider documents `lang`,
`preferLength`, `videoUrl`, `videoType` and `ext` as required, and the fifth is conditional in
prose rather than in the schema. A remote-file submission without it is rejected as an illegal
parameter after the job has been queued and claimed, so `validate()` derives it from the source
filename and refuses locally when it cannot.

**`preferLength` is an array of bucket numbers, not a duration.** `[0]` means "let the model
choose"; 1 to 4 are the documented length bands. Sending seconds here is an illegal parameter.

**`code` 2000 on submission does not mean the project was created.** The provider says so
explicitly: a valid-looking Google Drive URL that Drive then refuses returns 2000 and produces no
project. So submission is never treated as success on its own -- the orchestrator persists the
project id and the first poll is what confirms the project exists.

WHY CLIPPING IS DISABLED BY DEFAULT.

`VIZARD_ENABLED` defaults to false and `enabled()` is checked before anything billable. The
failure this prevents is not a crash: it is a deployment that picks up a key from the ambient
environment and starts consuming a paid account's upload minutes because the code path existed.
An explicit flag means provider access is a decision someone made, and `capabilities()` renders
the gap on the dashboard so the decision is informed.

API ACCESS IS A PAID FEATURE, AND THIS MODULE SAYS SO.

Vizard documents API access as available to paid plans only. `plan_status()` therefore reports
"a paid plan is required" as a configuration fact rather than letting an operator discover it as
a 4001 after wiring everything up. It cannot *verify* the plan without spending a request, so it
reports what is knowable -- whether a key is present -- and labels the rest honestly.

THE KEY IS READ HERE AND NEVER RETURNED.

`api_key()` is module-private by convention and used only by the two functions that build a
request. No probe, no capability, no error message and no dataclass in this module carries the
key, so there is nothing for a renderer or a log line to leak. The name
`VIZARDAI_API_KEY` is added to `safe.FIRST_PARTY_SECRET_ENVS`, so even a traceback that somehow
contained the value is scrubbed before it reaches a handler.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import promptguard

# ---------------------------------------------------------------------------------------------
# provider constants, transcribed from the Vizard API reference
# ---------------------------------------------------------------------------------------------

#: The documented open API base. Overridable so a test never reaches the network and so a
#: future version bump is configuration rather than an edit.
DEFAULT_BASE_URL = "https://elb-api.vizard.ai/hvizard-server-front/open-api/v1/project"

#: The header the provider authenticates with. Not `Authorization`: Vizard uses its own header
#: name, and sending a bearer token instead produces a 4001 that looks like a bad key.
API_KEY_HEADER = "VIZARDAI_API_KEY"

#: `videoType` -- where the provider should fetch the source from. Growth OS only ever submits
#: 1, because the source is a library asset exposed as a short-lived signed URL. The rest are
#: transcribed so the dashboard can explain what the provider supports and so an operator
#: pasting a YouTube link is told to use the documented value rather than being guessed for.
VIDEO_TYPES: dict[int, str] = {
    1: "Remote video file",
    2: "YouTube",
    3: "Google Drive",
    4: "Vimeo",
    5: "StreamYard",
    6: "TikTok",
    7: "Twitter (X)",
    9: "Twitch",
    10: "Loom",
    11: "Facebook",
    12: "LinkedIn",
    13: "Dropbox",
    14: "Instagram",
}

#: The only source type this adapter submits. A library asset is a remote file as far as the
#: provider is concerned.
VIDEO_TYPE_REMOTE_FILE = 1

#: File extensions the provider documents for `videoType=1`. Narrower than
#: `storage.ALLOWED_TYPES`, which is why `validate()` checks it separately: a `.webm` or `.mkv`
#: recording is storable here and not submittable there, and the operator needs that said before
#: a job is queued rather than as a 4004 afterwards.
SUBMITTABLE_EXTENSIONS: tuple[str, ...] = ("mp4", "3gp", "avi", "mov")

#: `preferLength` buckets. The key is the value sent; the text is what the dashboard shows.
PREFER_LENGTHS: dict[int, str] = {
    0: "Automatically chosen",
    1: "Under 30 seconds",
    2: "30 to 60 seconds",
    3: "60 to 90 seconds",
    4: "90 seconds to 3 minutes",
}

#: `ratioOfClip` -- the output shape for every clip in a submission.
ASPECT_RATIOS: dict[int, str] = {
    1: "9:16",
    2: "1:1",
    3: "4:5",
    4: "16:9",
}

#: Which `ratioOfClip` the provider uses when the parameter is omitted.
DEFAULT_ASPECT_RATIO = 1

#: `clipModel` -- v2 is documented as charged at 1.25x the v1 rate, which is why the multiplier
#: lives next to the name: a cost estimate that ignored it would understate a v2 submission by a
#: quarter.
CLIP_MODELS: dict[str, float] = {"clip_v1": 1.0, "clip_v2": 1.25}
DEFAULT_CLIP_MODEL = "clip_v1"

#: Bounds on `maxClipNumber`, as documented.
MIN_CLIP_NUMBER = 1
MAX_CLIP_NUMBER = 100

#: Longest `keywords` string this adapter will send. Not a provider limit -- a guard against a
#: form field pasting a whole brief into a field the model treats as topic hints.
MAX_KEYWORDS_CHARS = 500

#: Longest project name the provider is sent. Trimmed rather than refused: a long title is a
#: cosmetic problem and refusing the submission over it would be worse than shortening it.
MAX_PROJECT_NAME_CHARS = 120

#: Response codes, transcribed from the status-code tables for both endpoints. `1000` appears
#: only on query and means "still processing", which is the single most important value here:
#: treating it as an error would fail every project that had not finished yet.
CODE_OK = 2000
CODE_PROCESSING = 1000

#: code -> (exception class name, operator-facing sentence). The class is resolved below rather
#: than referenced directly so the table can sit above the definitions and stay readable as one
#: block.
CODE_MEANINGS: dict[int, str] = {
    2000: "The request was accepted.",
    1000: "Still processing.",
    4001: "Vizard rejected the API key.",
    4002: "Vizard could not create or clip the project.",
    4003: "Vizard rate-limited the request.",
    4004: "Vizard does not support this video format.",
    4005: "The video file is broken, or too long for editing mode.",
    4006: "Vizard rejected one of the request parameters.",
    4007: "The Vizard account has no remaining upload minutes.",
    4008: "Vizard could not download the video from the source URL.",
    4009: "Vizard considered the source URL invalid.",
    4010: "Vizard could not detect the spoken language. Set the language explicitly "
          "instead of leaving it on automatic.",
}

#: The provider's own recommendation. Floored in `poll_seconds()` so a tighter loop cannot be
#: configured: status checks count against the same rate limit submissions do.
RECOMMENDED_POLL_SECONDS = 30

#: `videoUrl` on a returned clip is documented as valid for seven days. Recorded because it
#: dictates the retrieval design: the URL is never cached, and a retry re-queries the project
#: for a fresh one rather than reusing a dead link.
CLIP_URL_TTL_DAYS = 7


# ---------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _rate(name: str) -> float | None:
    """A USD rate from the environment, or None when unset or unusable.

    None rather than 0.0, and the distinction is the point: zero renders as "this is free",
    which is the one thing an operator must never be told about a provider whose API requires a
    paid subscription. A malformed value is also None -- a typo that made a rate read as zero
    would be worse than one that made it read as unknown.
    """
    raw = _env(name)
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def enabled() -> bool:
    """Whether clipping may be attempted at all. False by default; see the module docstring."""
    return _flag("VIZARD_ENABLED", False)


def api_key() -> str:
    """The configured key. Used only to build a request header; never returned to a caller
    outside this module and never placed in a dataclass, a probe result or an error."""
    return _env("VIZARDAI_API_KEY")


def base_url() -> str:
    return _env("VIZARD_BASE_URL") or DEFAULT_BASE_URL


def poll_seconds() -> int:
    """Gap between polls. Floored at the provider's recommendation, not at a smaller number:
    a tighter loop spends the same rate limit that submissions need."""
    try:
        return max(RECOMMENDED_POLL_SECONDS,
                   int(_env("VIZARD_POLL_SECONDS", str(RECOMMENDED_POLL_SECONDS))))
    except ValueError:
        return RECOMMENDED_POLL_SECONDS


def project_timeout_seconds() -> int:
    """How long a project may take before it is failed. Measured from submission, never from the
    current poll, so a chain of polls cannot extend its own budget."""
    try:
        return max(300, int(_env("VIZARD_PROJECT_TIMEOUT_SECONDS", "5400")))
    except ValueError:
        return 5400


def request_timeout_seconds() -> int:
    """Socket timeout for one HTTP call. Short: these are JSON control-plane calls, and the
    clip download is a separate code path with its own, larger budget."""
    try:
        return max(5, int(_env("VIZARD_REQUEST_TIMEOUT_SECONDS", "60")))
    except ValueError:
        return 60


def source_url_ttl_seconds() -> int:
    """Lifetime of the signed URL Vizard fetches the source from.

    Long enough that the provider can pull a multi-hundred-megabyte file over a slow link,
    short enough that a leaked URL is not a standing grant on the asset.
    """
    try:
        return max(300, int(_env("VIZARD_SOURCE_URL_TTL_SECONDS", "3600")))
    except ValueError:
        return 3600


def max_clip_bytes() -> int:
    """Ceiling on one downloaded clip, enforced while streaming. A provider response is
    untrusted input, and an unbounded download is a disk-exhaustion bug."""
    try:
        return max(1024 * 1024, int(_env("VIZARD_MAX_CLIP_BYTES", str(1024 * 1024 * 1024))))
    except ValueError:
        return 1024 * 1024 * 1024


def max_source_minutes() -> float | None:
    """Longest source this adapter will submit, in minutes. None disables the check.

    A local guard on spend rather than a provider limit: minutes are the billing unit, so the
    duration of the file is the size of the charge, and a three-hour webinar submitted by
    accident is the expensive mistake worth refusing.
    """
    raw = _env("VIZARD_MAX_SOURCE_MINUTES")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def usd_per_minute() -> float | None:
    """Configured USD per source minute, or None. See `_rate` for why None and not zero."""
    return _rate("VIZARD_USD_PER_MINUTE")


def max_concurrent_per_org() -> int:
    """How many clipping projects one organisation may have in flight at once.

    A rate limit on *our* side of the provider, which is a different control from the budget
    and catches a different failure. A budget stops the month's spend exceeding a figure; this
    stops a single mistake -- a loop, a script, a stuck finger on a submit button -- spending
    the whole month's figure in a minute, before any ceiling has been reached and so before any
    refusal would fire.

    Three by default: enough for an operator working through a backlog, few enough that a
    runaway costs three submissions rather than thirty. Zero disables the limit.
    """
    try:
        return max(0, int(_env("VIZARD_MAX_CONCURRENT_PER_ORG", "3")))
    except ValueError:
        return 3


def max_per_day_per_org() -> int:
    """How many clipping submissions one organisation may authorise in a rolling 24 hours.

    The companion to the concurrency limit, for the slow runaway: a scheduled job that submits
    one project every ten minutes never exceeds three in flight and still spends a month's
    minutes in a day. Zero disables the limit.
    """
    try:
        return max(0, int(_env("VIZARD_MAX_PER_DAY_PER_ORG", "25")))
    except ValueError:
        return 25


def max_usd_per_request() -> float | None:
    """Hard ceiling on one submission's estimated cost. None disables the per-request cap."""
    raw = _env("VIZARD_MAX_USD_PER_REQUEST")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def default_language() -> str:
    """Spoken language sent as `lang` when the operator does not choose.

    Not 'auto': the provider documents 4010 ("cannot detect the spoken language") with the
    advice to set a specific code, so defaulting to automatic defaults to the failure mode.
    """
    return _env("VIZARD_DEFAULT_LANGUAGE", "en") or "en"


# ---------------------------------------------------------------------------------------------
# error taxonomy
# ---------------------------------------------------------------------------------------------
#
# The split that matters to the orchestrator is retry-or-not, so it is in the type rather than in
# a string a handler has to match on. `jobs.fail` retries with exponential backoff, which is
# right for a rate limit and wrong for an unsupported format: the second would burn three
# attempts and an hour of backoff on a request that can never succeed.
#
# `VizardPlanLimited` is separated from `VizardAuthRejected` deliberately. Both are "the account
# cannot do this", but one is fixed by pasting a key and the other by buying minutes, and an
# operator reading the dashboard needs to know which.

class VizardError(RuntimeError):
    """Base. `retryable` tells the job handler whether backing off could help."""

    retryable = False
    #: Provider code this maps from, when it came from one. 0 for local failures.
    code = 0


class VizardNotConfigured(VizardError):
    """Vizard is disabled, or the API key is missing. Needs a person."""


class VizardRequestInvalid(VizardError):
    """The request cannot be built: a bad length bucket, ratio, extension or language."""


class VizardAuthRejected(VizardError):
    """The provider rejected the key (4001). Not retryable -- the same key will be rejected."""


class VizardPlanLimited(VizardError):
    """The account has no remaining upload minutes (4007), or the plan excludes API access.

    Not retryable: backing off does not buy minutes, and retrying would spend three attempts
    learning the same thing. Needs a person to top up the account.
    """


class VizardRefused(VizardError):
    """The provider declined this source: unsupported format, broken file, undetectable
    language (4004, 4005, 4010). The same file refused once will be refused again."""


class VizardSourceUnreachable(VizardError):
    """The provider could not fetch the source URL (4008, 4009).

    Retryable, and the retry is meaningful rather than hopeful: the signed source URL is
    re-derived on every submission attempt, so a retry presents a fresh, unexpired grant.
    """

    retryable = True


class VizardRateLimited(VizardError):
    """Quota or rate limit (4003). Retryable -- this is exactly what backoff is for."""

    retryable = True


class VizardTimeout(VizardError):
    """The project did not finish inside `project_timeout_seconds()`.

    Not retryable as a submission: the project may still be processing and may already have
    consumed account minutes, so resubmitting risks paying twice. The row is failed with that
    said in words.
    """


class VizardProviderError(VizardError):
    """An unclassified provider or transport failure. Retryable."""

    retryable = True


#: Documented code -> the exception that expresses what to do about it. 4002 is mapped to the
#: retryable provider error rather than to a refusal because "project creation failed" is the
#: provider's generic failure and a transient one is the common case.
_CODE_ERRORS: dict[int, type[VizardError]] = {
    4001: VizardAuthRejected,
    4002: VizardProviderError,
    4003: VizardRateLimited,
    4004: VizardRefused,
    4005: VizardRefused,
    4006: VizardRequestInvalid,
    4007: VizardPlanLimited,
    4008: VizardSourceUnreachable,
    4009: VizardSourceUnreachable,
    4010: VizardRefused,
}


def error_for_code(code: int, detail: str = "") -> VizardError:
    """The right exception for a documented provider code.

    An unknown code becomes a retryable provider error: the provider may add codes, and
    refusing to retry something we do not recognise would turn a new transient condition into a
    permanent failure. The message names the code so an operator can look it up.
    """
    kind = _CODE_ERRORS.get(int(code), VizardProviderError)
    sentence = CODE_MEANINGS.get(int(code), f"Vizard returned an unrecognised code ({code}).")
    text = f"{sentence} (code {code})"
    if detail:
        text += f" {detail}"
    exc = kind(text)
    exc.code = int(code)
    return exc


# ---------------------------------------------------------------------------------------------
# capability probes
# ---------------------------------------------------------------------------------------------

def key_status() -> tuple[bool, str]:
    if not api_key():
        return False, ("VIZARDAI_API_KEY is empty. Generate a key in the Vizard workspace "
                       "settings under the API tab and set it server-side.")
    return True, "Configured."


def plan_status() -> tuple[bool, str]:
    """What is knowable about the account's entitlement without spending a request.

    Vizard documents API access as paid-plans-only, and there is no free introspection
    endpoint to confirm a plan. So this reports the configuration fact and labels the rest
    honestly rather than implying a verification that did not happen.
    """
    if not api_key():
        return False, ("Vizard API access requires a qualifying paid plan. No key is "
                       "configured, so the plan cannot be checked.")
    return True, ("A key is configured. Vizard grants API access to paid plans only; whether "
                  "this account qualifies is confirmed by the first submission, not by a "
                  "separate check.")


def rate_status() -> tuple[bool, str]:
    """Whether cost estimation is possible. False means estimates render as unknown, not zero."""
    if usd_per_minute() is None:
        return False, ("VIZARD_USD_PER_MINUTE is not set, so costs will show as unknown "
                       "rather than as zero. Vizard bills in account upload minutes and its "
                       "API returns no per-project price, so this rate is the only way to "
                       "estimate spend -- set it from the current Vizard price list.")
    return True, "Configured."


def capabilities() -> dict[str, tuple[bool, str]]:
    """Everything clipping needs and whether this deployment has it, for the dashboard.

    Same contract as `video.capabilities()` and `veo.capabilities()`: a map of name to
    (ok, explanation), where the explanation names configuration *variables* and never values.
    """
    return {
        "enabled": (enabled(), "VIZARD_ENABLED is true." if enabled()
                    else "VIZARD_ENABLED is false. Clipping is refused until it is set to "
                         "true."),
        "api_key": key_status(),
        "plan": plan_status(),
        "pricing": rate_status(),
    }


def ready() -> tuple[bool, list[str]]:
    """Whether a submission can be attempted, and every reason it cannot.

    Every reason rather than the first: an operator fixing configuration wants the whole list.
    Pricing is excluded on purpose -- an unconfigured rate makes the estimate unknown, which is
    a disclosure problem and not a reason to refuse clipping.
    """
    problems = [why for name, (ok, why) in capabilities().items()
                if not ok and name != "pricing"]
    return not problems, problems


def require_ready() -> None:
    """Raise the right error type when a submission cannot be attempted."""
    if not enabled():
        raise VizardNotConfigured(
            "Vizard is disabled. Set VIZARD_ENABLED=true once a paid plan and an API key are "
            "in place.")
    ok, why = key_status()
    if not ok:
        raise VizardNotConfigured(why)


# ---------------------------------------------------------------------------------------------
# instruction safety: what Vizard must never be asked to surface
# ---------------------------------------------------------------------------------------------
#
# This is a compliance control, not input hygiene, and it belongs here because here is where an
# instruction stops being text and becomes a billable request.
#
# `compliance.check()` governs the words a viewer reads in a draft. It cannot govern what an
# automatic clipper chooses to extract and caption. An instruction like "clip the part where he
# explains the 87% win rate" produces a short video whose burnt-in subtitle is a fabricated
# performance claim -- inside a clip whose eventual draft text may pass the gate cleanly, because
# no banned phrase ever appears in the copy anyone wrote.
#
# The same block list `veo.py` applies to generation prompts is therefore applied to the two
# free-text fields that steer Vizard: `keywords` and the headline instruction. Reusing
# `veo.PROMPT_BLOCK_PATTERNS` rather than copying it is deliberate: one vocabulary of forbidden
# claims, in one place, so a rule added for generated video also covers clipped video.

def instruction_problems(*texts: str) -> list[promptguard.PromptProblem]:
    """Every forbidden claim the clipping instructions ask Vizard to surface.

    Empty means the instructions may be submitted. Deterministic and case-insensitive, like
    `compliance.check` and `promptguard.prompt_problems`, and for the same reason: a model deciding
    what is compliant is a model that can be talked out of it.
    """
    found: list[promptguard.PromptProblem] = []
    for text in texts:
        found.extend(promptguard.prompt_problems(text or ""))
    return found


# ---------------------------------------------------------------------------------------------
# the request
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ClipRequest:
    """A validated clipping request. The only thing `submit()` accepts.

    Frozen, and built solely by `validate()`, so there is no path from a form field to the
    provider that skips a check. `estimated_cost_usd` is None when no rate is configured.

    `source_url` is held but deliberately excluded from `redacted()`: it is a short-lived signed
    grant on a private asset, so it must never reach a log line or a rendered page.
    """

    source_url: str
    video_type: int
    ext: str
    language: str
    prefer_lengths: tuple[int, ...]
    aspect_ratio: int
    clip_model: str
    subtitles: bool
    headline: bool
    remove_silence: bool
    auto_emoji: bool
    highlight_keywords: bool
    auto_broll: bool
    max_clip_number: int | None = None
    keywords: str = ""
    project_name: str = ""
    template_id: int | None = None
    source_duration_seconds: float | None = None
    estimated_cost_usd: float | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def payload(self) -> dict:
        """The JSON body to send. Built here so the wire format has exactly one producer.

        Optional parameters are omitted rather than sent as null: the provider documents
        defaults for them, and sending an explicit null is how a default becomes an illegal
        parameter.
        """
        body: dict[str, object] = {
            "lang": self.language,
            "preferLength": list(self.prefer_lengths),
            "videoUrl": self.source_url,
            "videoType": self.video_type,
            "ext": self.ext,
            "ratioOfClip": self.aspect_ratio,
            "subtitleSwitch": 1 if self.subtitles else 0,
            "headlineSwitch": 1 if self.headline else 0,
            "removeSilenceSwitch": 1 if self.remove_silence else 0,
            "emojiSwitch": 1 if self.auto_emoji else 0,
            "highlightSwitch": 1 if self.highlight_keywords else 0,
            "autoBrollSwitch": 1 if self.auto_broll else 0,
            "clipModel": self.clip_model,
        }
        if self.max_clip_number is not None:
            body["maxClipNumber"] = self.max_clip_number
        if self.keywords:
            body["keywords"] = self.keywords
        if self.project_name:
            body["projectName"] = self.project_name
        if self.template_id is not None:
            body["templateId"] = self.template_id
        return body

    def redacted(self) -> dict:
        """The request as it is safe to store and render: every choice, and no source URL.

        This is what `vizard_projects.configuration` holds, so a retry resubmits the request the
        operator approved rather than today's defaults -- and so the stored row cannot leak a
        signed grant on a private asset.
        """
        body = self.payload()
        body.pop("videoUrl", None)
        return body


def estimate_cost_usd(source_duration_seconds: float | None, clip_model: str = DEFAULT_CLIP_MODEL
                      ) -> float | None:
    """Estimated USD for clipping a source of this length, or None.

    None when no rate is configured or the duration is unknown. Callers must render that as
    unknown; this function will not substitute zero, and nothing downstream may either.

    An estimate, and not a price. Vizard bills account upload minutes and its API returns no
    per-project figure, so this is a configured rate multiplied by the source length and the
    documented model multiplier. A refused project may still have consumed minutes, a retry
    consumes them twice, and Vizard's own pricing changes without this file knowing. The cost
    dashboard labels it accordingly.
    """
    rate = usd_per_minute()
    if rate is None or not source_duration_seconds:
        return None
    multiplier = CLIP_MODELS.get(clip_model, 1.0)
    minutes = max(0.0, float(source_duration_seconds)) / 60.0
    return round(rate * minutes * multiplier, 4)


def _extension_of(filename: str) -> str:
    """The bare, lowercase extension of a filename, with no dot. Empty when there is none."""
    match = re.search(r"\.([A-Za-z0-9]+)$", (filename or "").strip())
    return match.group(1).lower() if match else ""


def validate(
    *,
    source_url: str,
    source_filename: str,
    language: str | None = None,
    prefer_lengths: tuple[int, ...] | list[int] = (0,),
    aspect_ratio: int = DEFAULT_ASPECT_RATIO,
    clip_model: str = DEFAULT_CLIP_MODEL,
    subtitles: bool = True,
    headline: bool = True,
    remove_silence: bool = False,
    auto_emoji: bool = False,
    highlight_keywords: bool = False,
    auto_broll: bool = False,
    max_clip_number: int | None = None,
    keywords: str = "",
    project_name: str = "",
    template_id: int | None = None,
    source_duration_seconds: float | None = None,
    video_type: int = VIDEO_TYPE_REMOTE_FILE,
    enforce_instruction_rules: bool = True,
) -> ClipRequest:
    """Build a ClipRequest or raise VizardRequestInvalid.

    Every rule here refuses locally what the provider would refuse remotely, plus the three
    rules the provider has no opinion about: the instruction block list above, the source-length
    ceiling, and the per-request cost cap. Refusing locally is not duplication -- a remote
    refusal has already cost a queued job, a claim, an attempt and a backoff, and in the last
    two cases it would have cost account minutes.
    """
    url = (source_url or "").strip()
    if not url:
        raise VizardRequestInvalid("No source URL was derived for this video.")
    if not url.lower().startswith("https://"):
        # The provider fetches this URL from the public internet. Anything but HTTPS would send
        # a signed grant on a private asset over plaintext.
        raise VizardRequestInvalid(
            "The source URL must be HTTPS. Configure MEDIA_BACKEND=s3 with a bucket, or set "
            "GROWTH_PUBLIC_URL to an HTTPS origin so a signed source link can be issued.")

    if video_type not in VIDEO_TYPES:
        raise VizardRequestInvalid(
            f"{video_type!r} is not a Vizard source type. Supported: "
            + ", ".join(f"{k} ({v})" for k, v in sorted(VIDEO_TYPES.items())) + ".")

    ext = _extension_of(source_filename)
    if video_type == VIDEO_TYPE_REMOTE_FILE:
        # Documented as required for remote files, and conditional in prose rather than in the
        # schema -- so it is easy to omit and the provider answers with an illegal-parameter
        # code after the job has already been claimed.
        if not ext:
            raise VizardRequestInvalid(
                "Vizard needs the source file extension and this asset's filename has none.")
        if ext not in SUBMITTABLE_EXTENSIONS:
            raise VizardRequestInvalid(
                f".{ext} is not a container Vizard accepts. It accepts "
                + ", ".join("." + e for e in SUBMITTABLE_EXTENSIONS)
                + ". Compose or re-export this recording as MP4 first.")

    buckets = tuple(dict.fromkeys(int(b) for b in (prefer_lengths or (0,))))
    if not buckets:
        raise VizardRequestInvalid("Choose at least one clip length preference.")
    unknown = [b for b in buckets if b not in PREFER_LENGTHS]
    if unknown:
        raise VizardRequestInvalid(
            f"{unknown} are not clip length preferences. Vizard accepts "
            + ", ".join(f"{k} ({v})" for k, v in PREFER_LENGTHS.items()) + ".")

    if aspect_ratio not in ASPECT_RATIOS:
        raise VizardRequestInvalid(
            f"{aspect_ratio!r} is not a Vizard output shape. Accepted: "
            + ", ".join(f"{k} ({v})" for k, v in ASPECT_RATIOS.items()) + ".")

    if clip_model not in CLIP_MODELS:
        raise VizardRequestInvalid(
            f"{clip_model!r} is not a Vizard clip model. Accepted: "
            + ", ".join(sorted(CLIP_MODELS)) + ".")

    if max_clip_number is not None:
        try:
            max_clip_number = int(max_clip_number)
        except (TypeError, ValueError):
            raise VizardRequestInvalid(
                "The maximum clip count must be a whole number.") from None
        if not MIN_CLIP_NUMBER <= max_clip_number <= MAX_CLIP_NUMBER:
            raise VizardRequestInvalid(
                f"The maximum clip count must be between {MIN_CLIP_NUMBER} and "
                f"{MAX_CLIP_NUMBER}; {max_clip_number} is outside that range.")

    if template_id is not None:
        try:
            template_id = int(template_id)
        except (TypeError, ValueError):
            raise VizardRequestInvalid("A Vizard template id must be a whole number.") from None

    lang = (language or default_language()).strip()
    if not re.fullmatch(r"[A-Za-z]{2,8}(-[A-Za-z0-9]{2,8})*", lang):
        # Shape only. The provider owns the supported-language list and checking it here would
        # mean transcribing a list that changes; what this catches is a form field that sent a
        # sentence or an empty string.
        raise VizardRequestInvalid(
            f"{lang!r} is not a language code. Use a code such as 'en' or 'en-US'.")

    trimmed_keywords = (keywords or "").strip()[:MAX_KEYWORDS_CHARS]
    if enforce_instruction_rules:
        problems = instruction_problems(trimmed_keywords, project_name)
        if problems:
            raise VizardRequestInvalid(
                "These clipping instructions ask Vizard to surface a claim this product may "
                "never make: "
                + "; ".join(f"{p.rule} ({p.match!r}) -- {p.guidance}" for p in problems))

    warnings: list[str] = []
    ceiling = max_source_minutes()
    if ceiling is not None and source_duration_seconds:
        minutes = float(source_duration_seconds) / 60.0
        if minutes > ceiling:
            raise VizardRequestInvalid(
                f"This source is {minutes:.1f} minutes and VIZARD_MAX_SOURCE_MINUTES is "
                f"{ceiling:g}. Vizard bills account upload minutes, so the length of the file "
                f"is the size of the charge. Trim it or raise the ceiling deliberately.")

    if source_duration_seconds is None:
        warnings.append("The source duration is unknown, so no cost could be estimated. "
                        "Run the media probe on this asset for an estimate.")

    estimate = estimate_cost_usd(source_duration_seconds, clip_model)
    cap = max_usd_per_request()
    if cap is not None and estimate is not None and estimate > cap:
        raise VizardRequestInvalid(
            f"This submission's estimated cost is ${estimate:.2f}, over the "
            f"${cap:.2f} VIZARD_MAX_USD_PER_REQUEST ceiling.")
    if estimate is None and usd_per_minute() is None:
        warnings.append("No VIZARD_USD_PER_MINUTE is configured, so this submission's cost "
                        "will be recorded as unknown rather than as zero.")

    return ClipRequest(
        source_url=url,
        video_type=int(video_type),
        ext=ext,
        language=lang,
        prefer_lengths=buckets,
        aspect_ratio=int(aspect_ratio),
        clip_model=clip_model,
        subtitles=bool(subtitles),
        headline=bool(headline),
        remove_silence=bool(remove_silence),
        auto_emoji=bool(auto_emoji),
        highlight_keywords=bool(highlight_keywords),
        auto_broll=bool(auto_broll),
        max_clip_number=max_clip_number,
        keywords=trimmed_keywords,
        project_name=(project_name or "").strip()[:MAX_PROJECT_NAME_CHARS],
        template_id=template_id,
        source_duration_seconds=source_duration_seconds,
        estimated_cost_usd=estimate,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------------------------
#
# `urllib` from the standard library, not `requests` or `httpx`, and that is a deployment
# decision rather than a preference: `growth_api/requirements.txt` is six lines and the API image
# is deliberately lean, and `video._pexels_pick` already reaches a provider this way. Adding an
# HTTP client to the runtime image for two JSON calls would be a new dependency in two images to
# save a dozen lines here.

@dataclass(frozen=True, slots=True)
class ProviderResponse:
    """One parsed provider reply. `code` is the provider's own status, not HTTP's."""

    code: int
    body: dict

    @property
    def ok(self) -> bool:
        return self.code == CODE_OK

    @property
    def processing(self) -> bool:
        return self.code == CODE_PROCESSING


def _call(method: str, path: str, body: dict | None = None) -> ProviderResponse:
    """One authenticated call, returning the parsed body or raising from the taxonomy.

    Every failure mode becomes a typed error here so no caller has to interpret an HTTP status,
    a socket error or a malformed body. The key is placed in a header and never in a URL,
    because a URL reaches access logs and proxies.
    """
    key = api_key()
    if not key:
        raise VizardNotConfigured(key_status()[1])

    url = base_url().rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {API_KEY_HEADER: key, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(request, timeout=request_timeout_seconds()) as response:
            raw = response.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        # The provider signals most conditions in the body's `code` with HTTP 200, so an HTTP
        # error is usually infrastructure. 401/403 is still mapped to an auth rejection because
        # that is what a gateway in front of the API would answer for a bad key.
        detail = f"HTTP {exc.code} from Vizard."
        if exc.code in (401, 403):
            raise VizardAuthRejected(detail) from None
        if exc.code == 429:
            raise VizardRateLimited(detail) from None
        raise VizardProviderError(detail) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise VizardProviderError(
            f"Vizard could not be reached ({type(exc).__name__}).") from None

    try:
        parsed = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise VizardProviderError("Vizard returned a response that is not JSON.") from None
    if not isinstance(parsed, dict):
        raise VizardProviderError("Vizard returned a response that is not an object.")

    try:
        code = int(parsed.get("code", 0))
    except (TypeError, ValueError):
        raise VizardProviderError("Vizard returned a response with no usable status code.") \
            from None
    return ProviderResponse(code=code, body=parsed)


@dataclass(frozen=True, slots=True)
class Submission:
    """What a successful `POST /create` yields.

    `accepted` is not `created`. The provider documents that code 2000 means the request was
    valid and the project is *being* created, and that creation can still fail afterwards -- so
    this type carries the id to poll with and makes no claim that a project exists.
    """

    external_project_id: str
    accepted: bool
    share_link: str = ""
    raw: dict = field(default_factory=dict)


def submit(request: ClipRequest) -> Submission:
    """Create a clipping project. The billable call.

    Raises from the taxonomy on any refusal, so the caller branches on a type. A successful
    return means the provider accepted the request and gave an id to poll; it does not mean
    clips will arrive.
    """
    require_ready()
    response = _call("POST", "/create", request.payload())
    if not response.ok:
        raise error_for_code(response.code, str(response.body.get("errMsg") or "")[:300])

    project_id = response.body.get("projectId")
    if project_id in (None, "", 0):
        # Accepted with no id is unusable: there would be nothing to poll and no way to find out
        # whether minutes were consumed. Surfaced as a provider error so it is visible rather
        # than silently becoming a project that never completes.
        raise VizardProviderError(
            "Vizard accepted the submission but returned no project id, so its progress cannot "
            "be tracked. Check the Vizard workspace before resubmitting -- this submission may "
            "already have consumed account minutes.")
    return Submission(
        external_project_id=str(project_id),
        accepted=True,
        share_link=str(response.body.get("shareLink") or ""),
        raw=response.body,
    )


@dataclass(frozen=True, slots=True)
class Clip:
    """One clip the provider reported. `url` is a temporary link, valid for seven days."""

    external_clip_id: str
    url: str
    duration_seconds: float | None
    title: str
    transcript: str
    viral_score: str
    viral_reason: str
    editor_url: str

    def captions_metadata(self) -> dict:
        """The provider's text and scoring, as stored on `vizard_clips.captions_metadata`.

        The URL is excluded: it expires in seven days, so storing it would preserve a dead
        link, and re-querying the project is the documented way to get a fresh one.
        """
        return {
            "title": self.title,
            "transcript": self.transcript,
            "viral_score": self.viral_score,
            "viral_reason": self.viral_reason,
            "editor_url": self.editor_url,
        }


@dataclass(frozen=True, slots=True)
class ProjectState:
    """One parsed `GET /query/{id}`."""

    done: bool
    processing: bool
    clips: tuple[Clip, ...]
    project_name: str = ""
    raw: dict = field(default_factory=dict)


def _clip_of(item: dict) -> Clip | None:
    """One provider clip object as a Clip, or None when it is unusable.

    A clip with no id or no URL is dropped rather than raising: the documented response is a
    list, one malformed element must not discard the ones that are fine, and the count of what
    was stored against what was reported is how `partially_completed` is detected.
    """
    if not isinstance(item, dict):
        return None
    clip_id = item.get("videoId")
    url = str(item.get("videoUrl") or "").strip()
    if clip_id in (None, "", 0) or not url:
        return None
    try:
        ms = float(item.get("videoMsDuration") or 0)
    except (TypeError, ValueError):
        ms = 0.0
    return Clip(
        external_clip_id=str(clip_id),
        url=url,
        duration_seconds=round(ms / 1000.0, 3) if ms > 0 else None,
        title=str(item.get("title") or "")[:300],
        transcript=str(item.get("transcript") or "")[:20000],
        viral_score=str(item.get("viralScore") or ""),
        viral_reason=str(item.get("viralReason") or "")[:2000],
        editor_url=str(item.get("clipEditorUrl") or ""),
    )


def poll(external_project_id: str) -> ProjectState:
    """Read one project's state.

    `code` 1000 is "still processing" and is the normal answer for most of a project's life, so
    it is a state and not an error. Anything else that is not 2000 raises from the taxonomy.
    """
    project_id = (external_project_id or "").strip()
    if not project_id:
        raise VizardRequestInvalid("No Vizard project id was recorded for this submission.")
    response = _call("GET", f"/query/{urllib.parse.quote(project_id, safe='')}")

    if response.processing:
        return ProjectState(done=False, processing=True, clips=(), raw=response.body)
    if not response.ok:
        raise error_for_code(response.code, str(response.body.get("errMsg") or "")[:300])

    reported = response.body.get("videos")
    items = reported if isinstance(reported, list) else []
    clips = tuple(c for c in (_clip_of(i) for i in items) if c is not None)
    if not clips:
        # 2000 with an empty list is documented as a legitimate intermediate state: the project
        # is accepted and the clips are not ready. Treating it as completion would finish a
        # project with nothing in it.
        return ProjectState(done=False, processing=True, clips=(),
                            project_name=str(response.body.get("projectName") or ""),
                            raw=response.body)
    return ProjectState(done=True, processing=False, clips=clips,
                        project_name=str(response.body.get("projectName") or ""),
                        raw=response.body)
