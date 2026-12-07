"""One small JSON-over-HTTPS client shared by the Bluesky, Mastodon, LinkedIn and Dev.to providers.

WHY THIS EXISTS AS A MODULE AND NOT FOUR COPIES.

`meta.request` is shaped for the Graph error envelope and `connectors._json_request` throws away
response headers. These four platforms need three things neither gives: the response *headers*
(LinkedIn returns the new post's id in `x-restli-id` and an empty body), a JSON request body, and
a rate-limit mapping that honours each platform's own wait. Writing that four times is how four
slightly different retry behaviours happen.

ERRORS ARE MAPPED TO THE SAME TYPES THE REST OF THE PACKAGE ALREADY HANDLES.

  401            -> `meta.TokenExpired`   remedy: reconnect, not retry
  429            -> `meta.RateLimited`    carries `retry_after`, which the job queue honours
  anything else  -> `ConnectorError`      the platform's own wording, trimmed

Reusing `meta`'s two exception classes is deliberate: `verify_destination` and the job worker
already know what to do with them, and a parallel pair would need that knowledge repeated.

TOKENS NEVER GO IN A URL. Every caller passes credentials through `headers`, so one cannot end up
in an access log, a proxy cache or an exception message.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .. import connectors
from . import meta

log = logging.getLogger(__name__)

#: Longest wait this will ever ask the queue to honour. A platform that says "retry in a day" is
#: reported as a quarter of an hour: the queue's own backoff then keeps probing instead of the
#: target sitting invisible for a day.
MAX_RETRY_SECONDS = 900.0


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    body: dict
    headers: dict = field(default_factory=dict)

    def header(self, name: str) -> str:
        return str(self.headers.get(name.lower(), "") or "")


def timeout_seconds() -> int:
    return connectors._timeout("SOCIAL_HTTP_TIMEOUT_SECONDS", 30)


def _retry_after(headers: dict) -> float:
    raw = str(headers.get("retry-after", "") or "").strip()
    try:
        return min(MAX_RETRY_SECONDS, max(1.0, float(raw)))
    except ValueError:
        return meta.DEFAULT_RETRY_SECONDS


def call(url: str, *, method: str = "GET", headers: dict | None = None,
         json_body: dict | None = None, data: bytes | None = None,
         content_type: str = "", label: str = "The platform",
         timeout: int | None = None) -> Reply:
    """One request. Raises on any non-2xx; returns status, parsed body and lowercase headers."""
    payload = data
    out_headers = dict(headers or {})
    if json_body is not None:
        payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        content_type = content_type or "application/json"
    if content_type:
        out_headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=payload, method=method)
    for key, value in out_headers.items():
        request.add_header(key, value)
    request.add_header("User-Agent",
                       connectors._env("SOCIAL_USER_AGENT") or connectors.DEFAULT_USER_AGENT)
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout or timeout_seconds()) as response:
            raw = response.read(4 * 1024 * 1024)
            status = response.status
            reply_headers = {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        text, reply_headers = "", {}
        try:
            text = (exc.read(4096) or b"").decode("utf-8", "replace")
            reply_headers = {k.lower(): v for k, v in exc.headers.items()}
        except Exception:                                    # pragma: no cover - defensive
            pass
        detail = connectors._short(text)
        if exc.code == 401:
            raise meta.TokenExpired(
                f"{label} rejected the credential (HTTP 401). It may have been revoked or may "
                f"have expired -- reconnect it rather than retrying. {detail}") from None
        if exc.code == 429:
            raise meta.RateLimited(
                f"{label} rate-limited this request (HTTP 429). The approval stands and the "
                f"publication retries on its own. {detail}",
                retry_after=_retry_after(reply_headers)) from None
        if exc.code == 403:
            raise connectors.ConnectorError(
                f"{label} refused this request (HTTP 403): the credential is valid but lacks "
                f"permission for it. {detail}") from None
        raise connectors.ConnectorError(
            f"{label} refused the request (HTTP {exc.code}). {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise connectors.ConnectorError(
            f"{label} could not be reached ({type(exc).__name__}).") from None

    parsed: dict = {}
    if raw:
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise connectors.ConnectorError(
                f"{label} returned a response that is not JSON.") from None
        parsed = value if isinstance(value, dict) else {"data": value}
    return Reply(status=status, body=parsed, headers=reply_headers)
