"""Google Veo 3.1 provider adapter: validation, submission, polling, retrieval, cost.

The boundary module for one external provider, in the shape `storage.py` established: capability
probes that *report* rather than raise, a derived request that nothing a caller sends can
subvert, and an error taxonomy the orchestrator can branch on. It holds no database handle, no
FastAPI dependency and no HTML, so every rule in it is testable without a schema or a session --
and `veostudio.py`, which owns the rows, the jobs and the dashboard, is the only module that
imports it.

WHAT IS PINNED TO THE PROVIDER'S DOCUMENTATION, AND WHAT THAT COSTS.

The constants below are transcribed from the Veo 3.1 model pages (`veo-3.1-generate-001` and
`veo-3.1-fast-generate-001`, both GA, released 17 November 2025). They are configuration, not
facts about the world: Google changes them, and a surprising refusal from the provider is more
likely a stale constant here than a bug in the caller. Each one is commented with what it is and
why refusing locally is better than letting the provider refuse.

Three of them are load-bearing and easy to get wrong:

**Veo 3.1 runs in `us-central1` only.** Not `ap-south-1`, where the rest of this deployment
lives. `region_status()` reports that rather than letting a caller discover it as a 404 after a
job has been queued, retried and backed off. It also means prompts and reference images leave
India for generation, which `REGION_NOTE` states in words because an operator approving a
campaign should know that before the first request, not after a compliance review.

**Four outputs per prompt is not four scenes.** `sampleCount` asks the model for several takes of
*one* prompt. A five-scene storyboard is five requests with five prompts. Conflating them is the
expensive mistake -- it bills four times for one scene and produces nothing for the other four --
so `MAX_OUTPUTS_PER_REQUEST` and `MAX_SCENES` are separate constants with that written next to
them, and this module never accepts a scene count at all. Scenes are `veostudio.py`'s unit.

**A reference image forces 8 seconds.** Veo 3.1 supports 4, 6 or 8 second clips from text, but
reference-image-to-video only at 8. `validate()` raises instead of silently changing a duration
the operator chose and the cost estimate they approved.

WHY GENERATION IS DISABLED BY DEFAULT.

`VEO_ENABLED` defaults to false and `enabled()` is checked before anything billable. The failure
this prevents is not a crash: it is a deployment that picks up a Google credential from the
ambient environment -- Application Default Credentials find a metadata server, a gcloud login or
a mounted key file without being asked -- and starts charging because the code path existed. An
explicit flag means provider access is a decision someone made, and `capabilities()` renders the
gap on the dashboard so the decision is informed.

CREDENTIALS NEVER PASS THROUGH THIS MODULE.

There is no API key parameter and no credential environment variable, because Vertex AI does not
use one: authentication is Application Default Credentials, resolved by the Google libraries from
Workload Identity Federation, an attached service account or `GOOGLE_APPLICATION_CREDENTIALS`.
This module therefore has no secret to leak, which is the strongest version of not leaking it. It
reports *whether* credentials resolved and never what they are, never the project id and never
the resolved principal.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------------------------
# provider constants, transcribed from the Veo 3.1 model documentation
# ---------------------------------------------------------------------------------------------

#: Clip lengths Veo 3.1 accepts, in seconds. Both the standard and fast models take 4, 6 or 8.
#: Validated locally because a fifth value is a request the provider rejects *after* the job has
#: been queued, claimed and charged against its retry budget.
DURATIONS: tuple[int, ...] = (4, 6, 8)

#: The only duration reference-image-to-video supports. See the module docstring.
REFERENCE_IMAGE_DURATION: int = 8

#: Aspect ratios Veo 3.1 accepts. Landscape and portrait, nothing else -- there is no 1:1.
ASPECT_RATIOS: tuple[str, ...] = ("16:9", "9:16")

#: Output resolutions this adapter offers. The standard model also documents 4K and the preview
#: models document more; 4K is deliberately omitted because the fast model does not support it
#: and a tier-dependent resolution list is a configuration surface that buys little here.
RESOLUTIONS: tuple[str, ...] = ("720p", "1080p")

#: Takes of ONE prompt the provider will return. Not the storyboard scene count -- see the
#: module docstring. This adapter always asks for one: a second take of the same prompt doubles
#: the charge and the operator has not asked to compare takes.
MAX_OUTPUTS_PER_REQUEST: int = 4

#: Frames per second Veo emits. Recorded because `video.FPS` defaults to 30 and the FFmpeg
#: filter chain in `video._visual_track` normalises every source with `fps=`, so a 24 FPS clip
#: composes correctly -- but only because that normalisation is there.
OUTPUT_FPS: int = 24

#: Largest reference image the provider accepts.
MAX_REFERENCE_IMAGE_BYTES: int = 20 * 1024 * 1024

#: Regions where Veo 3.1 is available. One, at the time of writing, and not the region this
#: deployment otherwise uses.
SUPPORTED_REGIONS: tuple[str, ...] = ("us-central1",)

#: Said in words on the dashboard, because it is a data-residency fact an operator should know
#: before approving a campaign rather than after.
REGION_NOTE = (
    "Veo 3.1 is served from us-central1 only. Prompts, reference images and generated clips "
    "are processed in the United States, while the rest of this deployment runs in ap-south-1."
)

#: The model ids this adapter is written against. Stable GA identifiers, not preview ones.
DEFAULT_MODEL_FAST = "veo-3.1-fast-generate-001"
DEFAULT_MODEL_STANDARD = "veo-3.1-generate-001"

#: Person and face generation. 'allow_adult' is the provider default; 'disallow' is offered so a
#: deployment that does not want synthetic people can say so once, in configuration.
PERSON_GENERATION_VALUES: tuple[str, ...] = ("allow_adult", "disallow")

#: Longest prompt this adapter will send. Not a provider limit -- a guard against a form field
#: pasting a whole script into one scene, which produces an unusable clip at full price.
MAX_PROMPT_CHARS: int = 2000
MIN_PROMPT_CHARS: int = 12

#: The documented default request rate for Veo generation on Vertex AI, per project per region.
#: Transcribed from the quota documentation, not measured, and said as such wherever it is
#: reported: a project's actual quota can be lower after a region move or higher after an
#: increase request, and this number is neither.
DOCUMENTED_REQUESTS_PER_MINUTE: int = 50

#: The Cloud Quotas service name Vertex AI quotas live under. Needed to read the real figure.
QUOTA_SERVICE: str = "aiplatform.googleapis.com"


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
    """A USD-per-second rate from the environment, or None when it is unset or unusable.

    None rather than 0.0, and the distinction is the point: zero renders as "this is free",
    which is the one thing an operator must never be told about a billable provider. A
    malformed value is also None -- a typo that made a rate read as zero would be worse than
    one that made it read as unknown.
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
    """Whether generation may be attempted at all. False by default; see the module docstring."""
    return _flag("VEO_ENABLED", False)


def project() -> str:
    return _env("GOOGLE_CLOUD_PROJECT")


def location() -> str:
    return _env("GOOGLE_CLOUD_LOCATION") or SUPPORTED_REGIONS[0]


def model_for(tier: str) -> str:
    if tier == "standard":
        return _env("VEO_MODEL_STANDARD") or DEFAULT_MODEL_STANDARD
    return _env("VEO_MODEL_FAST") or DEFAULT_MODEL_FAST


def models() -> dict[str, str]:
    return {"fast": model_for("fast"), "standard": model_for("standard")}


def max_scenes() -> int:
    """Storyboard scenes one pack may hold. A ceiling on a single operator action's spend."""
    try:
        return max(1, int(_env("VEO_MAX_SCENES", "5")))
    except ValueError:
        return 5


def operation_timeout_seconds() -> int:
    try:
        return max(60, int(_env("VEO_OPERATION_TIMEOUT_SECONDS", "1800")))
    except ValueError:
        return 1800


def poll_seconds() -> int:
    """Gap between polls. Floored at 5: a tighter loop spends quota on status checks."""
    try:
        return max(5, int(_env("VEO_POLL_SECONDS", "15")))
    except ValueError:
        return 15


def default_resolution() -> str:
    value = _env("VEO_DEFAULT_RESOLUTION", "720p")
    return value if value in RESOLUTIONS else "720p"


def person_generation() -> str:
    value = _env("VEO_PERSON_GENERATION", "allow_adult")
    return value if value in PERSON_GENERATION_VALUES else "allow_adult"


def output_gcs_uri() -> str:
    """Optional Cloud Storage prefix for provider output.

    Empty by default, which makes the provider return video bytes inline and keeps Google Cloud
    Storage out of the deployment entirely -- one fewer bucket, one fewer IAM grant and one
    fewer place a generated clip can be left behind. Set it when outputs grow past what an
    inline response carries comfortably; `veostudio` then fetches the object with authenticated
    access and transfers it into the existing S3 media storage, so the media library still has
    one source of truth.
    """
    return _env("VEO_OUTPUT_GCS_URI")


def max_usd_per_request() -> float | None:
    """Hard ceiling on one scene's estimated cost. None disables the per-request cap."""
    raw = _env("VEO_MAX_USD_PER_REQUEST")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def rates() -> dict[str, float | None]:
    return {
        "fast": _rate("VEO_FAST_USD_PER_SECOND"),
        "standard": _rate("VEO_STANDARD_USD_PER_SECOND"),
    }


# ---------------------------------------------------------------------------------------------
# error taxonomy
# ---------------------------------------------------------------------------------------------
#
# The split that matters to the orchestrator is retry-or-not, so it is in the type rather than
# in a string a handler has to match on. `jobs.fail` retries with exponential backoff, which is
# right for a rate limit and wrong for an invalid duration: the second would burn five attempts
# and an hour of backoff on a request that can never succeed.

class VeoError(RuntimeError):
    """Base. `retryable` tells the job handler whether backing off could help."""

    retryable = False


class VeoNotConfigured(VeoError):
    """Veo is disabled, or a required configuration value is missing. Needs a person."""


class VeoDependencyMissing(VeoError):
    """The google-genai SDK is not installed in this image. Needs a deployment change."""


class VeoRequestInvalid(VeoError):
    """The request cannot be built: a bad duration, aspect ratio, resolution or prompt."""


class VeoRefused(VeoError):
    """The provider declined to generate: a safety filter, a policy block, an RAI refusal.

    Not retryable, and the distinction from VeoProviderError is worth the separate type: the
    same prompt refused once will be refused again, so retrying spends quota to learn nothing.
    """


class VeoRateLimited(VeoError):
    """Quota or rate limit. Retryable -- this is exactly what backoff is for."""

    retryable = True


class VeoTimeout(VeoError):
    """The operation did not finish inside VEO_OPERATION_TIMEOUT_SECONDS.

    Not retryable as a *generation*: the operation may still be running and may still be
    charged, so resubmitting risks paying twice. The scene is failed with that said in words.
    """


class VeoProviderError(VeoError):
    """An unclassified provider or transport failure. Retryable."""

    retryable = True


# ---------------------------------------------------------------------------------------------
# capability probes
# ---------------------------------------------------------------------------------------------

def sdk_available() -> tuple[bool, str]:
    """Whether the official Google Gen AI SDK can be imported here.

    Reported rather than raised, in the shape `storage.s3_available` and `video.ffmpeg_available`
    established: the same image runs on the API host, where the SDK is deliberately absent, and
    on the media worker, where it is required. A probe lets the dashboard name the gap instead
    of an ImportError surfacing at submission time.
    """
    try:
        from google import genai  # noqa: F401
    except ImportError:
        return False, ("google-genai is not installed in this image. It is in "
                       "growth_api/requirements-worker.txt, not the API requirements, so "
                       "generation runs on the media worker.")
    return True, "google-genai"


#: Cached (expires_at, result) for the credential probe. See `credentials_available`.
_CREDENTIAL_CACHE: tuple[float, tuple[bool, str]] | None = None
_CREDENTIAL_TTL = 60.0


def credentials_available() -> tuple[bool, str]:
    """Whether Application Default Credentials resolve here.

    Resolves and discards. The principal, the project and the token are never returned: the
    answer is a boolean and a sentence, because this value is rendered on an admin page.

    Cached for a minute, and that is not a micro-optimisation. `google.auth.default()` walks a
    chain -- environment variable, well-known gcloud file, gcloud config, then the GCE metadata
    server -- and the last step is a network request that only *fails* on a host that is not on
    Google Cloud. On this deployment, which is AWS, that is every call. Uncached, every render
    of /admin/veo would pay for a doomed metadata lookup, so the dashboard would be slow for
    exactly the reason it exists to report.

    A minute is short enough that attaching a service account shows up on the next reload and
    long enough that a page render is free. `clear_cache()` exists for tests.
    """
    global _CREDENTIAL_CACHE
    import time

    now = time.monotonic()
    if _CREDENTIAL_CACHE is not None and _CREDENTIAL_CACHE[0] > now:
        return _CREDENTIAL_CACHE[1]

    try:
        import google.auth
    except ImportError:
        # Not cached: an ImportError is already cheap, and caching it would hide a worker image
        # that gained the dependency moments ago.
        return False, ("google-auth is not installed in this image. It is in "
                       "growth_api/requirements-worker.txt.")
    try:
        credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        result = ((True, "Application Default Credentials resolved.") if credentials is not None
                  else (False, "No Google Cloud credentials resolved on this host."))
    except Exception as exc:  # noqa: BLE001 - every resolution failure is the same answer here
        result = (False, (f"No Google Cloud credentials resolved on this host "
                          f"({type(exc).__name__}). Attach a service account, configure "
                          f"Workload Identity Federation, or set "
                          f"GOOGLE_APPLICATION_CREDENTIALS."))
    _CREDENTIAL_CACHE = (now + _CREDENTIAL_TTL, result)
    return result


def clear_cache() -> None:
    """Forget the credential probe result. For tests and for an operator-triggered recheck."""
    global _CREDENTIAL_CACHE
    _CREDENTIAL_CACHE = None


def project_status() -> tuple[bool, str]:
    if not project():
        return False, "GOOGLE_CLOUD_PROJECT is empty."
    return True, "Configured."


def region_status() -> tuple[bool, str]:
    """Whether the configured region can serve Veo at all.

    A warning rather than a hard stop would be the wrong call: an unsupported region produces a
    404 from the publisher model endpoint after the request has been queued and claimed, and the
    operator would read it as an outage.
    """
    where = location()
    if where in SUPPORTED_REGIONS:
        return True, f"{where}. {REGION_NOTE}"
    return False, (f"GOOGLE_CLOUD_LOCATION is {where!r}, which does not serve Veo 3.1. "
                   f"Supported: {', '.join(SUPPORTED_REGIONS)}. {REGION_NOTE}")


def model_status() -> tuple[bool, str]:
    """Whether the configured model ids look like Veo 3.1 GA identifiers.

    A name check, not a provider call: listing models costs a round trip on every dashboard
    render, and the mistake actually worth catching is a preview identifier left in
    configuration after the GA ones shipped.
    """
    configured = models()
    unknown = sorted(name for name in configured.values()
                     if not re.fullmatch(r"veo-3\.1(-fast|-lite)?-generate-001", name))
    if unknown:
        return False, ("VEO_MODEL_FAST / VEO_MODEL_STANDARD name a model this adapter was not "
                       "written against: " + ", ".join(unknown) + ". Expected the Veo 3.1 GA "
                       "ids " + DEFAULT_MODEL_FAST + " and " + DEFAULT_MODEL_STANDARD + ".")
    return True, configured["fast"] + " / " + configured["standard"]


def rate_status() -> tuple[bool, str]:
    """Whether cost estimation is possible. False means estimates render as unknown, not zero."""
    configured = rates()
    missing = sorted(tier for tier, value in configured.items() if value is None)
    if missing:
        return False, ("No USD-per-second rate configured for: " + ", ".join(missing) + ". "
                       "Estimates for those models will show as unknown rather than as zero. "
                       "Set VEO_FAST_USD_PER_SECOND and VEO_STANDARD_USD_PER_SECOND from the "
                       "current Vertex AI price list.")
    return True, "Configured for fast and standard."


def capabilities() -> dict[str, tuple[bool, str]]:
    """Everything generation needs and whether this host has it, for the dashboard.

    Same contract as `video.capabilities()`: a map of name to (ok, explanation), where the
    explanation names configuration *variables* and never values.
    """
    return {
        "enabled": (enabled(), "VEO_ENABLED is true." if enabled()
                    else "VEO_ENABLED is false. Generation is refused until it is set to true."),
        "sdk": sdk_available(),
        "credentials": credentials_available(),
        "project": project_status(),
        "region": region_status(),
        "models": model_status(),
        "pricing": rate_status(),
    }


def ready() -> tuple[bool, list[str]]:
    """Whether a generation request can be attempted, and every reason it cannot.

    Every reason rather than the first: an operator fixing configuration wants the whole list,
    and discovering the missing SDK only after setting the project is three deploys instead of
    one. Pricing is excluded on purpose -- an unconfigured rate makes the estimate unknown,
    which is a disclosure problem and not a reason to refuse generation.
    """
    problems = [why for name, (ok, why) in capabilities().items()
                if not ok and name != "pricing"]
    return not problems, problems


def require_ready() -> None:
    """Raise the right error type when generation cannot be attempted."""
    if not enabled():
        raise VeoNotConfigured(
            "Google Veo is disabled. Set VEO_ENABLED=true once the Google Cloud project, "
            "credentials and region are in place.")
    ok, why = sdk_available()
    if not ok:
        raise VeoDependencyMissing(why)
    for probe in (project_status, region_status, model_status, credentials_available):
        ok, why = probe()
        if not ok:
            raise VeoNotConfigured(why)


# ---------------------------------------------------------------------------------------------
# prompt safety: what Veo must never be asked to invent
# ---------------------------------------------------------------------------------------------
#
# This is a compliance control, not prompt hygiene, and it belongs here because here is where a
# prompt stops being text and becomes a billable request.
#
# `compliance.check()` governs the words a *viewer reads*: narration, captions, titles, CTAs.
# It cannot govern what a generative model draws, and a model asked for "a trading dashboard
# showing 87% win rate" will happily draw one. That frame is then a fabricated performance claim
# rendered as footage, inside a video whose script passed the gate -- an ASCI problem the text
# gate structurally cannot see, because no banned phrase ever appears in the narration.
#
# So the prompt is refused before submission. Refusing beats filtering: a cleaned-up prompt
# would still have been written by someone who wanted the forbidden frame, and the operator
# needs to know that rather than receive a quietly different clip.
#
# The rule for operators, stated on the dashboard: Veo generates *cinematic* footage. Product
# interface, readable text, logos, disclaimers, figures and CTAs are overlaid later by
# `video.py`'s FFmpeg stage, from real recordings and real brand assets.

PROMPT_BLOCK_PATTERNS: dict[str, str] = {
    "ui_or_screenshot": r"\b(screenshot|screen[- ]?cap|app (?:screen|interface|ui)|user interface"
                        r"|dashboard (?:ui|screen|interface)|trading (?:platform|terminal|app)"
                        r"|exchange (?:interface|screen)|broker(?:age)? (?:screen|interface)"
                        r"|login screen|order book|trading view|candlestick chart)\b",
    "readable_text": r"\b(readable text|legible text|text (?:that )?(?:says|reading|overlay)"
                     r"|words? (?:that )?says?|caption(?:s)? (?:saying|reading)|subtitle"
                     r"|logo (?:of|saying|reading)|brand name|watermark|sign (?:that )?reads)\b",
    "account_or_balance": r"\b(account balance|portfolio value|wallet balance|balance of"
                          r"|profit(?: and loss|/loss| ?& ?loss)|p&l|equity curve"
                          r"|\$[\d,]+(?:\.\d+)? (?:profit|gain|balance|portfolio))\b",
    # The `\w*` suffixes are load-bearing. An earlier version alternated on bare stems and a
    # trailing `\b`, so "40% returns" did not match: `return` consumed six characters and the
    # word boundary then failed against the `s`. Plurals are the normal way a person writes
    # this, which made the rule miss its most likely input.
    "performance_figures": r"\b(win[- ]?rates?|returns? of|roi of|\d+(?:\.\d+)?\s*%\s*"
                           r"(?:return|profit|gain|win|accura|up|down)\w*|backtest results?"
                           r"|performance (?:chart|graph|report)|historical returns?"
                           r"|track record|sharpe)\b",
    "testimonial": r"\b(testimonial|happy customer saying|customer review|client saying"
                   r"|five[- ]star review|success story of)\b",
    "chart_with_numbers": r"\b(chart (?:showing|with) (?:numbers|figures|percentages|gains|"
                          r"profits|returns)|graph (?:showing|with) (?:numbers|figures|"
                          r"percentages|gains|profits|returns)|rising (?:profit|return)"
                          r"|green candles? going up|line going up and to the right)\b",
}


@dataclass(frozen=True, slots=True)
class PromptProblem:
    rule: str
    match: str
    guidance: str


#: One sentence per rule, telling the operator what to do instead. Fixed text: this is rendered,
#: so it carries no prompt content beyond the matched phrase.
PROMPT_GUIDANCE: dict[str, str] = {
    "ui_or_screenshot": "Veo invents interfaces that do not exist. Record the real VyomQuant "
                        "screen, upload it to the media library, and compose it in.",
    "readable_text": "Generated text comes out malformed and unreviewed. Titles, logos, "
                     "captions, disclaimers and CTAs are overlaid during rendering.",
    "account_or_balance": "A generated balance or P&L figure is a fabricated financial claim. "
                          "Never put one on screen, generated or real.",
    "performance_figures": "A return, win rate or backtest figure is a performance claim. "
                           "product_facts.json forbids these anywhere, in any medium.",
    "testimonial": "A generated person praising the product is a fabricated testimonial.",
    "chart_with_numbers": "A rising chart implies a return. Use abstract motion, not a "
                          "performance shape.",
}


def prompt_problems(prompt: str) -> list[PromptProblem]:
    """Every forbidden frame a scene prompt asks for. Empty means the prompt may be submitted.

    Deterministic and case-insensitive, like `compliance.check`, and for the same reason: a
    model deciding what is compliant is a model that can be talked out of it.
    """
    found: list[PromptProblem] = []
    for rule, pattern in PROMPT_BLOCK_PATTERNS.items():
        for match in re.finditer(pattern, prompt or "", flags=re.IGNORECASE):
            found.append(PromptProblem(rule=rule, match=match.group(0),
                                       guidance=PROMPT_GUIDANCE[rule]))
    return found


# ---------------------------------------------------------------------------------------------
# the request
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class SceneRequest:
    """A validated single-scene generation request. The only thing `submit` accepts.

    Frozen, and built solely by `validate()`, so there is no path from a form field to the
    provider that skips a check. `estimated_cost_usd` is None when no rate is configured.
    """

    prompt: str
    model: str
    model_tier: str
    duration_seconds: int
    aspect_ratio: str
    resolution: str
    negative_prompt: str = ""
    person_generation: str = "allow_adult"
    #: Raw bytes and MIME of an optional first frame. Bytes rather than a storage key: this
    #: module does not read storage, which keeps it testable without a backend.
    reference_image: bytes | None = None
    reference_mime: str = ""
    sample_count: int = 1
    estimated_cost_usd: float | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_image_to_video(self) -> bool:
        return self.reference_image is not None


def estimate_cost_usd(model_tier: str, duration_seconds: int, scenes: int = 1) -> float | None:
    """Estimated USD for `scenes` clips of `duration_seconds` on `model_tier`.

    None when the tier has no configured rate. Callers must render that as unknown; this
    function will not substitute zero, and nothing downstream may either.

    An estimate, and not a price. It is the configured rate multiplied by the seconds asked
    for, which is not the same as an invoice: a refused generation may still be billed, a
    retried scene bills twice, and Google's own rate changes without this file knowing. The
    cost dashboard labels it accordingly.
    """
    rate = rates().get(model_tier)
    if rate is None:
        return None
    return round(rate * max(0, int(duration_seconds)) * max(0, int(scenes)), 4)


def validate(
    *,
    prompt: str,
    model_tier: str = "fast",
    duration_seconds: int = 8,
    aspect_ratio: str = "16:9",
    resolution: str | None = None,
    negative_prompt: str = "",
    reference_image: bytes | None = None,
    reference_mime: str = "",
    sample_count: int = 1,
    enforce_prompt_rules: bool = True,
) -> SceneRequest:
    """Build a SceneRequest or raise VeoRequestInvalid.

    Every rule here refuses locally what the provider would refuse remotely, plus the two rules
    the provider has no opinion about: the prompt-content block list above, and the per-request
    cost cap. Refusing locally is not duplication -- a remote refusal has already cost a queued
    job, a claim, an attempt and a backoff, and in the cost cap's case it would have cost money.
    """
    text = (prompt or "").strip()
    if len(text) < MIN_PROMPT_CHARS:
        raise VeoRequestInvalid(
            f"A scene prompt needs at least {MIN_PROMPT_CHARS} characters describing the shot.")
    if len(text) > MAX_PROMPT_CHARS:
        raise VeoRequestInvalid(
            f"This scene prompt is {len(text)} characters; the limit is {MAX_PROMPT_CHARS}. "
            f"One scene is one shot, not a whole script.")

    if model_tier not in ("fast", "standard"):
        raise VeoRequestInvalid(
            f"{model_tier!r} is not a Veo model tier. Choose 'fast' or 'standard'.")

    if aspect_ratio not in ASPECT_RATIOS:
        raise VeoRequestInvalid(
            f"{aspect_ratio!r} is not an aspect ratio Veo 3.1 supports. "
            f"Choose one of: {', '.join(ASPECT_RATIOS)}.")

    chosen_resolution = resolution or default_resolution()
    if chosen_resolution not in RESOLUTIONS:
        raise VeoRequestInvalid(
            f"{chosen_resolution!r} is not a resolution this adapter offers. "
            f"Choose one of: {', '.join(RESOLUTIONS)}.")

    try:
        seconds = int(duration_seconds)
    except (TypeError, ValueError):
        raise VeoRequestInvalid(
            f"{duration_seconds!r} is not a clip length. Veo 3.1 accepts "
            f"{', '.join(str(d) for d in DURATIONS)} seconds.") from None
    if seconds not in DURATIONS:
        raise VeoRequestInvalid(
            f"Veo 3.1 generates {', '.join(str(d) for d in DURATIONS)} second clips; "
            f"{seconds} is not one of them.")

    try:
        takes = int(sample_count)
    except (TypeError, ValueError):
        takes = 0
    if not 1 <= takes <= MAX_OUTPUTS_PER_REQUEST:
        raise VeoRequestInvalid(
            f"sample_count asks for takes of one prompt and must be between 1 and "
            f"{MAX_OUTPUTS_PER_REQUEST}. A multi-scene campaign is several requests, not "
            f"several takes of one.")

    if reference_image is not None:
        if not reference_image:
            raise VeoRequestInvalid("The reference image is empty.")
        if len(reference_image) > MAX_REFERENCE_IMAGE_BYTES:
            raise VeoRequestInvalid(
                f"The reference image is {len(reference_image) // (1024 * 1024)} MB; Veo "
                f"accepts up to {MAX_REFERENCE_IMAGE_BYTES // (1024 * 1024)} MB.")
        if not (reference_mime or "").startswith("image/"):
            raise VeoRequestInvalid(
                "A reference image needs an image MIME type; "
                f"{reference_mime or 'none'} was given.")
        if seconds != REFERENCE_IMAGE_DURATION:
            raise VeoRequestInvalid(
                f"Reference-image-to-video is only supported at "
                f"{REFERENCE_IMAGE_DURATION} seconds on Veo 3.1. Either set this scene to "
                f"{REFERENCE_IMAGE_DURATION} seconds or remove the reference image -- the "
                f"duration is not changed silently, because it is what the cost estimate was "
                f"approved against.")

    if enforce_prompt_rules:
        problems = prompt_problems(text)
        if problems:
            raise VeoRequestInvalid(
                "This prompt asks Veo to invent something that must never be generated: "
                + "; ".join(f"{p.rule} ({p.match!r}) -- {p.guidance}" for p in problems))

    estimate = estimate_cost_usd(model_tier, seconds, takes)
    cap = max_usd_per_request()
    if cap is not None and estimate is not None and estimate > cap:
        raise VeoRequestInvalid(
            f"This request's estimated cost (${estimate:.2f}) is over the "
            f"VEO_MAX_USD_PER_REQUEST cap of ${cap:.2f}.")

    warnings: list[str] = []
    if estimate is None:
        warnings.append(
            f"No VEO_{model_tier.upper()}_USD_PER_SECOND rate is configured, so this scene's "
            f"cost is unknown rather than zero.")
    ok, why = region_status()
    if ok:
        warnings.append(REGION_NOTE)
    else:
        warnings.append(why)

    return SceneRequest(
        prompt=text,
        model=model_for(model_tier),
        model_tier=model_tier,
        duration_seconds=seconds,
        aspect_ratio=aspect_ratio,
        resolution=chosen_resolution,
        negative_prompt=(negative_prompt or "").strip()[:MAX_PROMPT_CHARS],
        person_generation=person_generation(),
        reference_image=reference_image,
        reference_mime=reference_mime,
        sample_count=takes,
        estimated_cost_usd=estimate,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------------------------
# the provider calls
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Operation:
    """A provider long-running operation, as this adapter reports it.

    `name` is the resumption token the caller persists. `done` plus exactly one of `gcs_uri`,
    `video_bytes` or `error` is the terminal shape; a non-terminal poll returns done=False and
    nothing else, which is what the poll job re-schedules on.
    """

    name: str
    done: bool
    gcs_uri: str = ""
    mime: str = ""
    video_bytes: bytes | None = None
    error: str = ""
    #: True when the provider filtered the output rather than failing. A refusal, not a fault.
    filtered: bool = False

    @property
    def succeeded(self) -> bool:
        return self.done and not self.error and (bool(self.gcs_uri)
                                                 or self.video_bytes is not None)


#: Swapped in tests, in the shape `integrations._build_opener` established. A test must never
#: reach a real provider: generation is billable, so a suite that could call it is a suite that
#: can produce an invoice.
_CLIENT_FACTORY = None


def _client():
    """The Gen AI SDK client, pointed at Vertex AI.

    `vertexai=True` with an explicit project and location rather than relying on the ambient
    GOOGLE_GENAI_USE_* environment: the same process may run with other Google configuration
    present, and generation must go to the project this application was configured for or to
    nothing at all.
    """
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY()
    ok, why = sdk_available()
    if not ok:
        raise VeoDependencyMissing(why)
    from google import genai

    try:
        return genai.Client(vertexai=True, project=project(), location=location())
    except Exception as exc:  # noqa: BLE001 - classified below, message never echoed raw
        raise _classify(exc) from exc


#: Substrings that identify a provider response as a quota or rate problem. Matched on the
#: exception's own text because the SDK raises a single error class for most HTTP failures and
#: the status code is not always reachable as an attribute.
_RATE_MARKERS = ("429", "resource_exhausted", "resource exhausted", "quota", "rate limit",
                 "too many requests")
_REFUSAL_MARKERS = ("safety", "blocked", "responsible ai", "rai", "prohibited", "policy",
                    "sensitive", "violat")
_CONFIG_MARKERS = ("403", "permission_denied", "permission denied", "not found", "404",
                   "unauthenticated", "401", "api not enabled", "has not been used",
                   "billing")


def _classify(exc: BaseException) -> VeoError:
    """Map a provider or transport exception onto this module's taxonomy.

    The exception's text is read to classify and then **discarded**: the message this returns is
    written here, so a provider error body carrying a signed URL, a token or a project
    identifier cannot reach a log line or an admin page through it. Only the exception's type
    name survives, which is the same bargain `safe.safe_detail` makes.
    """
    if isinstance(exc, VeoError):
        return exc
    text = f"{type(exc).__name__}: {exc}".lower()
    kind = type(exc).__name__
    if any(marker in text for marker in _RATE_MARKERS):
        return VeoRateLimited(
            f"Veo rate-limited or quota-exhausted this request ({kind}). It will be retried "
            f"with backoff.")
    if any(marker in text for marker in _REFUSAL_MARKERS):
        return VeoRefused(
            f"Veo declined to generate this scene ({kind}). A safety or policy filter refused "
            f"the prompt, so retrying it unchanged will refuse again. Re-prompt the scene.")
    if any(marker in text for marker in _CONFIG_MARKERS):
        return VeoNotConfigured(
            f"Veo refused this request for an access or configuration reason ({kind}). Check "
            f"that the Vertex AI API is enabled on the project, that billing is active, that "
            f"the service account holds roles/aiplatform.user, and that "
            f"GOOGLE_CLOUD_LOCATION is a region serving Veo 3.1.")
    return VeoProviderError(f"Veo could not be reached or returned an unexpected failure "
                            f"({kind}). It will be retried with backoff.")


def _config(request: SceneRequest):
    """The SDK config object for one request."""
    from google.genai import types

    fields: dict[str, object] = {
        "aspect_ratio": request.aspect_ratio,
        "duration_seconds": request.duration_seconds,
        "resolution": request.resolution,
        "number_of_videos": request.sample_count,
        "person_generation": request.person_generation,
    }
    if request.negative_prompt:
        fields["negative_prompt"] = request.negative_prompt
    destination = output_gcs_uri()
    if destination:
        fields["output_gcs_uri"] = destination
    # Built field by field rather than passed as one literal because GenerateVideosConfig
    # rejects an unknown keyword, and the SDK has renamed fields between minor versions. An
    # unsupported name costs that one option and a warning, not the whole request.
    while True:
        try:
            return types.GenerateVideosConfig(**fields)
        except TypeError as exc:
            dropped = next((name for name in list(fields) if name in str(exc)), None)
            if dropped is None or len(fields) == 1:
                raise VeoProviderError(
                    "The installed google-genai SDK does not accept this adapter's generation "
                    "options. Pin google-genai to a version this adapter was written against."
                ) from exc
            fields.pop(dropped)


def submit(request: SceneRequest) -> Operation:
    """Start one generation operation and return it, without waiting.

    Returns as soon as the provider has accepted the request, which is the whole point: an 8
    second clip takes minutes, `jobs.LEASE_MINUTES` is 15, and a handler that waited would hold
    a lease it can lose and block the single API process while doing nothing. The operation name
    is persisted by the caller and polling is a separate job.

    This is the billable call. Everything that can be checked has been checked by `validate()`
    before reaching here.
    """
    require_ready()
    client = _client()
    kwargs: dict[str, object] = {
        "model": request.model,
        "prompt": request.prompt,
        "config": _config(request),
    }
    if request.reference_image is not None:
        from google.genai import types

        kwargs["image"] = types.Image(image_bytes=request.reference_image,
                                      mime_type=request.reference_mime)
    try:
        operation = client.models.generate_videos(**kwargs)
    except Exception as exc:  # noqa: BLE001 - classified, never echoed raw
        raise _classify(exc) from exc
    name = getattr(operation, "name", "") or ""
    if not name:
        raise VeoProviderError(
            "Veo accepted the request but returned no operation name, so its progress cannot "
            "be followed. Treat this scene as possibly charged and re-prompt a new one rather "
            "than retrying.")
    return _read(operation, name)


def poll(operation_name: str) -> Operation:
    """Current state of a previously submitted operation.

    Takes the name rather than an operation object because the caller is a fresh worker process
    that holds nothing from the submission: the name in `veo_scenes.provider_operation_id` is
    the only state that survives, which is what makes polling resumable after a crash.
    """
    require_ready()
    if not (operation_name or "").strip():
        raise VeoRequestInvalid("No operation name to poll.")
    client = _client()
    try:
        operation = client.operations.get(_operation_handle(operation_name))
    except Exception as exc:  # noqa: BLE001 - classified, never echoed raw
        raise _classify(exc) from exc
    return _read(operation, operation_name)


def cancel(operation_name: str) -> tuple[bool, str]:
    """Ask the provider to stop an operation.

    Returns (cancelled, explanation) rather than raising, because cancellation is best-effort
    everywhere it is offered and the caller's next move does not depend on it: the scene is
    marked cancelled locally either way. A provider that has already finished the work will
    still bill for it, which the explanation says rather than implying the charge was avoided.
    """
    if not (operation_name or "").strip():
        return False, "No operation name to cancel."
    try:
        require_ready()
        client = _client()
        canceller = getattr(client.operations, "cancel", None)
        if canceller is None:
            return False, ("The installed google-genai SDK exposes no operation cancel. The "
                           "scene is marked cancelled locally; any work already done is still "
                           "billable.")
        canceller(_operation_handle(operation_name))
    except Exception as exc:  # noqa: BLE001 - best effort by contract
        return False, (f"Veo did not confirm cancellation ({type(exc).__name__}). The scene is "
                       f"marked cancelled locally; work already done is still billable.")
    return True, ("Cancellation requested. Generation already completed before this call is "
                  "still billable.")


def _operation_handle(operation_name: str):
    """Rebuild something the SDK's `operations.get` accepts from a persisted name.

    The SDK wants an operation object, and a resumed poll has only the string. The typed
    constructor is tried first; the fallback is a minimal object carrying the one attribute the
    call reads. The fallback exists because this is the single place the adapter depends on an
    SDK internal shape, and losing resumable polling to a field rename would strand every
    in-flight scene.
    """
    try:
        from google.genai import types
    except ImportError:
        # Not an error here. `_client()` has already run `require_ready()`, which raises
        # VeoDependencyMissing when the SDK is genuinely absent, so reaching this point means
        # the caller supplied its own client -- a test, or a future transport. The minimal
        # handle below carries the one attribute `operations.get` reads, so raising would only
        # make the fallback unreachable.
        types = None
    for attribute in ("GenerateVideosOperation", "Operation"):
        constructor = getattr(types, attribute, None) if types is not None else None
        if constructor is None:
            continue
        try:
            return constructor(name=operation_name)
        except Exception:  # noqa: BLE001 - try the next shape
            continue

    class _Handle:
        name = operation_name

    return _Handle()


def _read(operation, name: str) -> Operation:
    """Normalise an SDK operation into this module's Operation.

    Defensive about shape on purpose. This adapter reports a terminal outcome exactly once per
    scene and that outcome decides whether money is recorded as spent, so a field that moved
    between SDK versions must surface as "not done yet" -- which is re-polled -- rather than as
    a silent success with no video.
    """
    done = bool(getattr(operation, "done", False))
    error = getattr(operation, "error", None)
    if error:
        message = ""
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("code") or "")
        else:
            message = str(getattr(error, "message", "") or "")
        # The provider's own message is classified and discarded for the reason _classify
        # documents; only the resulting fixed sentence is kept.
        classified = _classify(RuntimeError(message or "operation failed"))
        return Operation(name=name, done=True, error=str(classified),
                         filtered=isinstance(classified, VeoRefused))

    if not done:
        return Operation(name=name, done=False)

    response = getattr(operation, "response", None) or getattr(operation, "result", None)
    generated = getattr(response, "generated_videos", None) if response is not None else None
    if not generated:
        # Done, no error, no video: the provider filtered every output. The documented shape is
        # `raiMediaFilteredCount`, and reaching here without it is the same operator outcome.
        filtered_count = 0
        for holder in (response, operation):
            value = getattr(holder, "rai_media_filtered_count", None) if holder else None
            if value:
                filtered_count = int(value)
                break
        return Operation(
            name=name, done=True, filtered=True,
            error=("Veo completed without returning a video: every output was filtered"
                   + (f" ({filtered_count} filtered)" if filtered_count else "")
                   + ". The prompt was refused on content grounds, so re-prompt the scene "
                     "rather than retrying it. This generation may still be billable."))

    video = getattr(generated[0], "video", None) or generated[0]
    uri = str(getattr(video, "uri", "") or "")
    data = getattr(video, "video_bytes", None)
    mime = str(getattr(video, "mime_type", "") or "video/mp4")
    if not uri and data is None:
        return Operation(name=name, done=False)
    return Operation(name=name, done=True, gcs_uri=uri, video_bytes=data, mime=mime)


def download_gcs(gcs_uri: str) -> bytes:
    """Fetch a provider output object from Cloud Storage with authenticated access.

    Only reached when `VEO_OUTPUT_GCS_URI` is configured. The object is read into memory and
    handed to the caller, which stores it through `storage.save_*` -- so Cloud Storage is a
    transfer buffer and never a second media library. Nothing here makes an object public and
    no signed URL is minted: the read uses the worker's own credentials.
    """
    # Parsed before the import, deliberately. A malformed location is a malformed location
    # whether or not google-cloud-storage happens to be installed, and checking the dependency
    # first would report a missing package as the problem on a host that has it.
    if not gcs_uri.startswith("gs://"):
        raise VeoProviderError("Veo returned an output location this adapter cannot read.")
    bucket_name, _, blob_name = gcs_uri[len("gs://"):].partition("/")
    if not bucket_name or not blob_name:
        raise VeoProviderError("Veo returned a malformed output location.")
    try:
        from google.cloud import storage as gcs
    except ImportError as exc:
        raise VeoDependencyMissing(
            "google-cloud-storage is not installed in this image, and VEO_OUTPUT_GCS_URI is "
            "set. Either install it on the worker or clear VEO_OUTPUT_GCS_URI to have Veo "
            "return video bytes inline."
        ) from exc
    try:
        client = gcs.Client(project=project() or None)
        payload = client.bucket(bucket_name).blob(blob_name).download_as_bytes()
    except Exception as exc:  # noqa: BLE001 - classified, never echoed raw
        raise _classify(exc) from exc
    if not payload:
        raise VeoProviderError("The generated video object is empty.")
    return payload


def fetch_video(operation: Operation) -> bytes:
    """The generated MP4's bytes, from wherever the provider put them."""
    if operation.video_bytes is not None:
        return operation.video_bytes
    if operation.gcs_uri:
        return download_gcs(operation.gcs_uri)
    raise VeoProviderError("This operation carries no generated video to retrieve.")


# ---------------------------------------------------------------------------------------------
# preflight: verifying provider access without generating anything
# ---------------------------------------------------------------------------------------------
#
# WHY THIS EXISTS. Everything above can be tested against a fake client, and is. What cannot be
# tested that way is whether *this deployment's* Google Cloud project really works: whether the
# Vertex AI API is enabled, whether billing is active, whether the service account actually holds
# roles/aiplatform.user, whether the region serves Veo.
#
# Without a preflight, the first answer to all four arrives as a failed generation -- which is
# billable, takes minutes, and reports the cause as one classified sentence. That is a poor way
# to learn that an API was never enabled.
#
# So the steps below prove as much as can be proven for nothing:
#
#   config       every required variable is set, and the region serves Veo
#   sdk          google-genai imports here
#   credentials  Application Default Credentials resolve AND mint an access token -- this is the
#                step that proves the identity is real, not merely configured
#   model        the publisher model's metadata is readable, which requires the API to be
#                enabled and the caller to hold permission on the project
#
# None of them submits a generation, so running this costs nothing and can be run as often as
# an operator likes. It is a command rather than a dashboard button on purpose: it belongs on
# the worker, where the credentials are, and `/admin/veo`'s status card deliberately makes no
# network call so the page cannot be slow because Google is.
#
#   docker compose -f docker-compose.worker.yml exec media-worker python -m app.veo

@dataclass(frozen=True, slots=True)
class PreflightStep:
    name: str
    ok: bool
    detail: str
    #: True when the step could not run because an earlier one failed. Reported as skipped
    #: rather than failed, because "we never got far enough to find out" is not the same
    #: finding as "we asked and it said no".
    skipped: bool = False


def _token_check() -> tuple[bool, str]:
    """Mint an access token from the resolved credentials.

    Resolution alone is not proof: `google.auth.default()` succeeds on a host with a
    well-formed but revoked key file. Refreshing is what shows the identity is live. The token
    is used for nothing and is never returned, logged or rendered.
    """
    try:
        import google.auth
        import google.auth.transport.requests
    except ImportError:
        return False, ("google-auth is not installed in this image. It is in "
                       "growth_api/requirements-worker.txt.")
    try:
        credentials, resolved_project = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        credentials.refresh(google.auth.transport.requests.Request())
    except Exception as exc:  # noqa: BLE001 - the message is written here, not echoed
        return False, (f"Credentials did not produce an access token ({type(exc).__name__}). "
                       f"The identity may be revoked, the key file malformed, or Workload "
                       f"Identity Federation misconfigured.")
    if not getattr(credentials, "token", None):
        return False, "Credentials resolved but produced no access token."
    mismatch = ""
    if resolved_project and project() and resolved_project != project():
        # Worth saying: generation goes to GOOGLE_CLOUD_PROJECT, so a credential belonging to a
        # different project is a bill on one and a permission error on the other.
        mismatch = (" The credential's own default project differs from GOOGLE_CLOUD_PROJECT; "
                    "generation uses GOOGLE_CLOUD_PROJECT.")
    return True, "Credentials resolved and minted an access token." + mismatch


def _model_check(tier: str) -> tuple[bool, str]:
    """Read the publisher model's metadata. Free, and requires real permission.

    This is the step that distinguishes "configured" from "working": a project with the Vertex
    AI API disabled, billing inactive, or a service account lacking roles/aiplatform.user fails
    here, and fails for nothing rather than for the price of a clip.
    """
    name = model_for(tier)
    try:
        client = _client()
    except VeoError as exc:
        return False, str(exc)
    getter = getattr(getattr(client, "models", None), "get", None)
    if getter is None:
        return False, ("The installed google-genai SDK exposes no model metadata read, so "
                       "permission cannot be verified without generating. Treat the first "
                       "real generation as the test, and keep VEO_MAX_USD_PER_REQUEST low.")
    try:
        getter(model=name)
    except Exception as exc:  # noqa: BLE001 - classified, never echoed raw
        return False, f"{name}: {_classify(exc)}"
    return True, f"{name} is readable, so the API is enabled and the caller has permission."


def _quota_check() -> tuple[bool, str, bool]:
    """Report the project's real Veo request quota when it can be read, and say so when it cannot.

    Returns `(ok, detail, skipped)`.

    THIS STEP NEVER FAILS PREFLIGHT, AND THAT IS DELIBERATE. A quota is not provider access: a
    project with the documented default quota and no way to read it generates video perfectly
    well. Returning a failure here would gate `VEO_ENABLED` on an optional client library,
    which would teach operators to ignore the exit code -- and an exit code nobody trusts is
    worse than no check. So an unreadable quota is reported `skipped`, with the documented
    default named as documentation rather than as a measurement.

    The read itself needs `roles/cloudquotas.viewer`, which the generation service account has
    no reason to hold. That is the common case, not an error, and it reads as "not verifiable
    from here" rather than as a permission problem to go and fix.
    """
    documented = (f"Not verifiable from this host. Google documents a default of "
                  f"{DOCUMENTED_REQUESTS_PER_MINUTE} generation requests per minute per "
                  f"project per region; this deployment submits one scene per job tick, well "
                  f"under it. Confirm the project's real figure in the Google Cloud console "
                  f"under IAM & Admin > Quotas.")
    try:
        from google.cloud import cloudquotas_v1
    except ImportError:
        return True, ("google-cloud-quotas is not installed, so the live quota cannot be read. "
                      + documented), True
    if not project():
        return True, "GOOGLE_CLOUD_PROJECT is not set, so there is no project to query.", True
    try:
        client = cloudquotas_v1.CloudQuotasClient()
        parent = (f"projects/{project()}/locations/{location()}/services/{QUOTA_SERVICE}")
        found: list[str] = []
        for info in client.list_quota_infos(parent=parent):
            name = (getattr(info, "metric_display_name", "") or "").lower()
            if "veo" not in name and "video" not in name:
                continue
            dimensions = getattr(info, "dimensions_infos", None) or []
            value = ""
            for dimension in dimensions:
                details = getattr(dimension, "details", None)
                if details is not None and getattr(details, "value", None) is not None:
                    value = str(details.value)
                    break
            found.append(f"{getattr(info, 'metric_display_name', '')}: {value or 'unspecified'}")
        if found:
            return True, "Live quota: " + "; ".join(found[:4]), False
        return True, ("The Cloud Quotas API returned no Veo-specific quota for this project "
                      "and region, which usually means the project is on the defaults. "
                      + documented), True
    except Exception as exc:  # noqa: BLE001 - classified, never echoed raw
        # Most often a missing roles/cloudquotas.viewer on the generation service account,
        # which is the correct state for it to be in.
        return True, (f"The Cloud Quotas API could not be read ({type(exc).__name__}), most "
                      f"likely because this identity has no roles/cloudquotas.viewer -- which "
                      f"is not something generation needs. " + documented), True


def preflight() -> list[PreflightStep]:
    """Verify provider access end to end without generating anything. Costs nothing.

    Stops meaningfully rather than cascading: once a step fails, the ones that depend on it are
    reported `skipped`, so the output names one cause instead of four symptoms.
    """
    steps: list[PreflightStep] = []

    problems = [why for name, (ok, why) in capabilities().items()
                if not ok and name not in ("pricing", "sdk", "credentials")]
    steps.append(PreflightStep(
        "config", not problems,
        "Project, region and model identifiers are set." if not problems
        else " ".join(problems)))

    sdk_ok, sdk_why = sdk_available()
    steps.append(PreflightStep("sdk", sdk_ok, sdk_why))

    if not sdk_ok:
        steps.append(PreflightStep("credentials", False, "Not checked: the SDK is missing.",
                                   skipped=True))
        steps.append(PreflightStep("model", False, "Not checked: the SDK is missing.",
                                   skipped=True))
        return steps

    token_ok, token_why = _token_check()
    steps.append(PreflightStep("credentials", token_ok, token_why))

    if not token_ok or not steps[0].ok:
        steps.append(PreflightStep(
            "model", False,
            "Not checked: fix the configuration and credentials first.", skipped=True))
        return steps

    for tier in ("fast", "standard"):
        ok, why = _model_check(tier)
        steps.append(PreflightStep(f"model:{tier}", ok, why))

    quota_ok, quota_why, quota_skipped = _quota_check()
    steps.append(PreflightStep("quota", quota_ok, quota_why, skipped=quota_skipped))
    return steps


def _print_preflight() -> int:
    """`python -m app.veo` on the worker. Prints each step and exits non-zero on any failure.

    Non-zero matters: this is the check to put in front of flipping `VEO_ENABLED` to true, and
    a check nobody can gate on is a check nobody runs twice.
    """
    rows = preflight()
    width = max(len(step.name) for step in rows)
    print("Google Veo preflight -- no generation is submitted, nothing is billable.\n")
    for step in rows:
        state = "SKIP" if step.skipped else ("ok" if step.ok else "FAIL")
        print(f"  {state:<4} {step.name:<{width}}  {step.detail}")
    failed = [step for step in rows if not step.ok and not step.skipped]
    print()
    if failed:
        # Every step skipped in a cascade is skipped because an earlier step FAILed, so the
        # failure list already names the cause. Reporting the skips as a second problem would
        # print one broken deployment as several.
        print(f"{len(failed)} check(s) failed. Leave VEO_ENABLED=false until they pass.")
        return 1
    # A step that is skipped with nothing failed above it was skipped for an acceptable reason
    # -- the quota read is the only one, and provider access does not depend on it. Exiting
    # non-zero here would gate VEO_ENABLED on an optional client library and teach everyone to
    # ignore this exit code.
    unverified = [step for step in rows if step.skipped]
    rate_ok, rate_why = rate_status()
    line = "Provider access is working"
    line += (" and cost estimation is configured." if rate_ok else f". {rate_why}")
    if unverified:
        line += (" Not verified, and not required for generation: "
                 + ", ".join(step.name for step in unverified) + ".")
    print(line)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a command, not imported
    raise SystemExit(_print_preflight())
