"""Non-disclosure layer for operator-facing failure text.

Requirements 8.2, 8.3 and 8.4. The guarantee is structural, not cosmetic: safe_detail cannot
be handed a secret, an origin, a response body or a response header, because it accepts no
free-form string at all. Its only text input is a Reason drawn from a closed enum, each member
mapping to a fixed sentence. Everything else it takes is a type that cannot carry a credential:
an exception class, an integer status, and configuration variable NAMES validated against the
registry and the first-party declaration list.

Variable names are safe to render because they are declared in source and already public.
Values never are.

RedactingFilter covers the log path, which safe_detail cannot reach: a caller may log a request
header or an environment value without going through this module, so the filter scrubs those
values from every record regardless of which handler emits it.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from enum import Enum

from . import registry

#: Shape of an environment variable name. Used while the registry is still empty.
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")

#: First-party variable NAMES that safe_detail may render, whether or not they are secrets and
#: whether or not the registry declares them. Names are declared in source and already public;
#: values never are, which is why this set is independent of FIRST_PARTY_SECRET_ENVS below.
#: SENTRY_ORG_SLUG and FX_RATE_BASE_URL are deliberately here and not there: declaring either as
#: a secret would have _secret_values() scrub the organisation name or the provider host out of
#: every log line that mentions it.
DECLARED_FIRST_PARTY_ENVS: tuple[str, ...] = (
    "SAAS_READONLY_DSN",
    "FX_RATE_BASE_URL",
    "FX_RATE_API_KEY",
    "PAYOUT_SETTLEMENT_CURRENCY",
    "REF_USER_RATE_PCT",
    "SENTRY_ORG_SLUG",
)

#: Request headers whose values must never reach a log record (R8.4). Case-insensitive.
SENSITIVE_HEADERS: frozenset[str] = frozenset(
    {"authorization", "api_access_token", "x-n8n-api-key"}
)

#: Replacement for a redacted value. Fixed, so it can be grepped for.
REDACTED = "[redacted]"

#: Shortest environment value worth redacting. Two characters would match ordinary log text.
_MIN_REDACTABLE = 6


class Reason(str, Enum):
    """Closed vocabulary of operator-facing failure reasons.

    The closure is the point: a caller cannot phrase its own message, so no caller can
    interpolate a URL or a token into user-visible text.
    """

    NOT_CONFIGURED = "not_configured"
    CONFIGURATION_ERROR = "configuration_error"
    AUTH_REJECTED = "auth_error"
    ENDPOINT_MISMATCH = "endpoint_mismatch"
    HTTP_ERROR = "http_error"
    UNREACHABLE = "unreachable"
    PROBE_ERROR = "probe_error"
    RATE_LIMITED = "rate_limited"
    NOT_IN_CATALOG = "not_in_catalog"
    PAYLOAD_REJECTED = "payload_rejected"
    DEPENDENCY_MISSING = "dependency_missing"


_TEMPLATES: dict[Reason, str] = {
    Reason.NOT_CONFIGURED: "Not configured.",
    Reason.CONFIGURATION_ERROR: "A configured value is not usable.",
    Reason.AUTH_REJECTED: "The product rejected the configured credential.",
    Reason.ENDPOINT_MISMATCH: "The product returned 404 for the configured path.",
    Reason.HTTP_ERROR: "The product returned an unexpected status.",
    Reason.UNREACHABLE: "The product could not be reached.",
    Reason.PROBE_ERROR: "The probe failed unexpectedly.",
    Reason.RATE_LIMITED: "The product rate-limited the request. Try again later.",
    Reason.NOT_IN_CATALOG: "That operation is not in the action catalog.",
    Reason.PAYLOAD_REJECTED: "The submitted fields were rejected.",
    Reason.DEPENDENCY_MISSING: "A required configuration value is missing.",
}


class UnsafeDetail(ValueError):
    """Raised when a caller passes something that is not a configuration variable name."""


def _permitted_names() -> frozenset[str]:
    """Every variable name safe_detail may render: registry-declared plus first-party.

    The union is load-bearing. _check_var enforces membership as soon as this set is non-empty,
    and the registry is non-empty now, so a first-party name missing from both halves makes
    safe_detail raise instead of telling the operator which variable to set — on the unhappy
    path, which is the only path that renders the message.
    """
    try:
        declared = registry.declared_env_names()
    except Exception:
        declared = frozenset()
    return declared | frozenset(DECLARED_FIRST_PARTY_ENVS)


def _check_var(name: str) -> str:
    """Admit a configuration variable NAME; reject anything that could carry a value.

    Membership in _permitted_names() is the test. The name-shape fallback below is retained
    for the degenerate case of an empty permitted set, which DECLARED_FIRST_PARTY_ENVS now
    rules out; it is kept so an import-time registry failure cannot leave this unusable.
    """
    if not isinstance(name, str):
        raise UnsafeDetail("check_vars takes variable names, got " + type(name).__name__)
    permitted = _permitted_names()
    if permitted:
        if name not in permitted:
            raise UnsafeDetail(
                repr(name) + " is not a variable name declared in the registry; "
                "safe_detail renders names, never values"
            )
        return name
    if not _ENV_NAME.match(name):
        raise UnsafeDetail(
            repr(name) + " is not a valid environment variable name; "
            "safe_detail renders names, never values"
        )
    return name


def safe_detail(
    reason: Reason,
    *,
    exception: BaseException | type[BaseException] | None = None,
    http_status: int | None = None,
    check_vars: Sequence[str] = (),
) -> str:
    """Build operator-facing failure text that cannot contain a secret or an origin.

    There is deliberately no message parameter. reason selects a fixed sentence, exception
    contributes only a type name, http_status only an integer, and check_vars only variable
    names. Serves R8.2 and R8.3.
    """
    if not isinstance(reason, Reason):
        raise UnsafeDetail("reason must be a Reason member, not free text")
    parts = [_TEMPLATES[reason]]
    if http_status is not None:
        if isinstance(http_status, bool) or not isinstance(http_status, int):
            raise UnsafeDetail("http_status must be an int")
        parts.append("Status " + str(http_status) + ".")
    if exception is not None:
        kind = exception if isinstance(exception, type) else type(exception)
        if not (isinstance(kind, type) and issubclass(kind, BaseException)):
            raise UnsafeDetail("exception must be an exception or exception class")
        parts.append("(" + kind.__name__ + ")")
    names = sorted({_check_var(n) for n in check_vars})
    if names:
        parts.append("Check: " + ", ".join(names) + ".")
    return " ".join(parts)


def safe_http_exception(
    status_code: int,
    reason: Reason,
    *,
    exception: BaseException | type[BaseException] | None = None,
    http_status: int | None = None,
    check_vars: Sequence[str] = (),
):
    """An HTTPException whose detail came from safe_detail.

    Exists so the HTTP path cannot format its own detail and sidestep the guarantee.
    """
    from fastapi import HTTPException

    return HTTPException(
        status_code=status_code,
        detail=safe_detail(
            reason,
            exception=exception,
            http_status=http_status,
            check_vars=check_vars,
        ),
    )


#: First-party credentials. The registry declares the product connectors, but these belong to
#: Growth OS itself and are just as damaging in a log line, so R8.4 covers them too. Kept as a
#: literal list because there is no registry to enumerate them: they predate it.
FIRST_PARTY_SECRET_ENVS: tuple[str, ...] = (
    "XAI_API_KEY",
    # The AI Company: the second model provider and the three read or draft credentials its tools use.
    "ANTHROPIC_API_KEY",
    "SAAS_API_READ_SECRET",
    "GITHUB_AGENT_TOKEN",
    "RAZORPAY_READ_KEY_ID",
    "RAZORPAY_READ_KEY_SECRET",
    "VOXCPM_API_KEY",
    "GPU_MEDIA_API_KEY",
    "PIXABAY_API_KEY",
    "HF_TOKEN",
    "POSTIZ_API_KEY",
    "TIKTOK_CLIENT_SECRET",
    "PINTEREST_CLIENT_SECRET",
    "SMTP_PASSWORD",
    "GROWTH_SECRET",
    "GROWTH_API_KEY",
    "ADMIN_PASSWORD",
    "POSTGRES_PASSWORD",
    "PRODUCT_WEBHOOK_SECRET",
    "TELEGRAM_BOT_TOKEN",
    "YOUTUBE_API_KEY",
    "FB_PAGE_TOKEN",
    "DEVTO_API_KEY",
    "DISCORD_WEBHOOK_URL",
    "SAAS_READONLY_DSN",
    "FX_RATE_API_KEY",
    # Creative production providers. The Vizard key is a bearer credential on a paid account,
    # and the Adobe client secret is half of an OAuth pair; both are plausible contents of a
    # provider traceback, which is exactly what this filter exists for. The Adobe *client id* is
    # deliberately absent: it is documented as browser-visible, and declaring it as a secret
    # would have _secret_values() scrub it out of every log line that mentions it.
    "VIZARDAI_API_KEY",
    "ADOBE_EXPRESS_CLIENT_SECRET",
    # Native social publishing. `SOCIAL_SECRET_KEY` is the Fernet key for credentials stored at
    # rest, so it is the one value here that would unlock all the others; the rest are the
    # per-platform credentials themselves. Client *ids* are deliberately absent on the same
    # reasoning as the Adobe client id: they identify an application rather than authenticate
    # it, and declaring one as a secret would have `_secret_values()` scrub it out of every log
    # line that mentions it.
    #
    # NOTE ON PROVENANCE: these entries were restored from compiled bytecode after a mistaken
    # `git checkout` in a shared working tree discarded the uncommitted edit that added them.
    # The names are exact; the original explanatory comments were lost with the file and this
    # paragraph stands in for them. Whoever owns the social publishing feature should replace
    # this note with the real rationale.
    "SOCIAL_SECRET_KEY",
    "SOCIAL_SECRET_KEY_PREVIOUS",
    # The two refresh tokens are now deployment-wide *fallbacks*: `social/oauth.py` stores a
    # per-account token encrypted in `social_accounts.token_ciphertext`. They stay declared
    # because an existing install still reads them, and a fallback credential in a log line is
    # exactly as damaging as a primary one.
    "REDDIT_CLIENT_SECRET",
    "REDDIT_REFRESH_TOKEN",
    "X_CLIENT_SECRET",
    "X_REFRESH_TOKEN",
    "DISCORD_BOT_TOKEN",
    "DISCORD_CLIENT_SECRET",
    # Meta: Facebook Pages, Instagram and Threads (social/meta.py). Every one of these is a
    # bearer credential that `meta.request` sends in an Authorization header, so the plausible
    # leak is a traceback or a debug log rather than a URL -- which is what this filter is for.
    #
    # `FB_APP_SECRET` is here even though it is only used by one function
    # (facebook.exchange_for_page_token): it is half of an app credential, and the exchange call
    # is exactly the kind of one-off an operator runs while watching the logs.
    #
    # FB_PAGE_ID, THREADS_USER_ID, INSTAGRAM_USER_ID and FB_APP_ID are deliberately absent, on
    # the same reasoning as the Adobe and X client ids: they name an object or an application
    # rather than authenticate anything, and declaring one as a secret would have
    # `_secret_values()` scrub a Page id out of every log line that mentions it -- including the
    # ones an operator needs in order to debug which Page a post went to.
    "FB_APP_SECRET",
    "THREADS_ACCESS_TOKEN",
    "INSTAGRAM_ACCESS_TOKEN",
    # Bluesky, Mastodon, LinkedIn and Dev.to (social/bluesky.py and siblings). BLUESKY_HANDLE,
    # MASTODON_INSTANCE and LINKEDIN_AUTHOR_URN name an account rather than authenticate it, so
    # they are deliberately absent, for the reason FB_PAGE_ID is.
    "BLUESKY_APP_PASSWORD",
    "MASTODON_ACCESS_TOKEN",
    "LINKEDIN_ACCESS_TOKEN",
    # YouTube uploads (social/youtube.py). The client id names an application and is absent for
    # the reason FB_APP_ID is.
    "YOUTUBE_CLIENT_SECRET",
    "YOUTUBE_REFRESH_TOKEN",
    # Settings an owner can enter on /admin/pipeline/setup (settings.py). The service-account
    # JSON is a Google private key; the Pexels key is a bearer credential.
    "PEXELS_API_KEY",
    "GOOGLE_SERVICE_ACCOUNT_JSON",
    # The Google service account that reads Search Console for the blog (searchconsole.py).
    "GSC_SERVICE_ACCOUNT_JSON",
    # Not secrets. Declared anyway because _secret_values() skips any value shorter than
    # _MIN_REDACTABLE = 6, and their real values ("INR", "20") are three and two characters, so
    # neither is redactable at its real value. Membership only bites if a deployment sets
    # something long, which is the case worth covering and costs nothing to cover.
    "PAYOUT_SETTLEMENT_CURRENCY",
    "REF_USER_RATE_PCT",
)


def _secret_values() -> tuple[str, ...]:
    """Current values of every credential variable the registry declares.

    Read per call rather than cached: the registry grows when task 4.3 lands, and a deployment
    may rotate a credential without restarting. Longest first, so a value containing another
    is redacted whole.
    """
    values = set()
    try:
        names = set(registry.secret_env_names())
    except Exception:
        names = set()
    names.update(FIRST_PARTY_SECRET_ENVS)
    for name in names:
        value = os.environ.get(name) or ""
        if len(value) >= _MIN_REDACTABLE:
            values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


_HEADER_VALUE = re.compile(
    "(?i)(" + "|".join(re.escape(h) for h in sorted(SENSITIVE_HEADERS)) + ")"
    r"(\s*[:=]\s*|\s+)"
    r"(?:(bearer|basic|token|apikey)(\s+))?"
    r"([^\s,;]+)"
)


def _mask_header(m: re.Match) -> str:
    """Keep the header name and any auth scheme; redact the credential itself.

    The scheme matters: without consuming it, a header like "Authorization: Bearer abc123"
    would have its value group match only "Bearer" and leave the real token in the record.
    The scheme is not a secret, so it stays, which keeps the line useful for debugging.
    """
    scheme = m.group(3) or ""
    gap = m.group(4) or ""
    return m.group(1) + m.group(2) + scheme + gap + REDACTED


def scrub(text: str) -> str:
    """Remove sensitive header values and declared credential values from text."""
    if not text:
        return text
    cleaned = _HEADER_VALUE.sub(_mask_header, text)
    for value in _secret_values():
        if value in cleaned:
            cleaned = cleaned.replace(value, REDACTED)
    return cleaned


class RedactingFilter(logging.Filter):
    """Scrub credential values from every log record (R8.4).

    A filter rather than a formatter, so it applies whichever handler emits the record.
    Installed once in the application lifespan.

    The record is rendered first and its args then cleared. Scrubbing msg and args separately
    looks cheaper but corrupts the record: redacting a value that sits next to a %s can remove
    the placeholder while leaving args populated, and the record then raises at emit time.
    Rendering once also means a credential passed as an argument is scrubbed in context.

    It never raises. A logging filter that throws destroys the ability to report anything at
    all, which is worse than one unredacted line, so every step is guarded and the record
    always passes.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            try:
                rendered = record.getMessage()
            except Exception:
                rendered = str(record.msg)
            record.msg = scrub(rendered)
            record.args = ()
        except Exception:
            pass
        return True
