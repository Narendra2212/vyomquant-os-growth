"""HTTPS for tools: fixed hosts, no redirects, bounded responses, and no secret in any error."""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any

from ..tool_registry import ToolFailure

MAX_BYTES = 2_000_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def call(url: str, *, service: str, method: str = "GET", headers: dict[str, str] | None = None,
         body: bytes | None = None, timeout: float = 20, max_bytes: int = MAX_BYTES,
         opener: Any = None) -> tuple[int, dict[str, str], bytes]:
    """(status, headers, body) for 2xx and 3xx; a ToolFailure with a stable code otherwise."""
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with (opener or _opener).open(request, timeout=timeout) as reply:
            data = reply.read(max_bytes + 1)
            status, found = reply.status, {k.lower(): v for k, v in reply.headers.items()}
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, b""
        code = {401: "auth_rejected", 403: "auth_rejected", 404: "not_found",
                409: "conflict", 422: "rejected", 429: "rate_limited"}.get(
            exc.code, "upstream_error" if exc.code >= 500 else "rejected")
        raise ToolFailure(code, f"{service} returned HTTP {exc.code}.",
                          unknown=method != "GET" and exc.code >= 500) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError):
        raise ToolFailure("unreachable", f"{service} could not be reached.",
                          unknown=method != "GET") from None
    if len(data) > max_bytes:
        raise ToolFailure("too_large", f"{service} returned more data than allowed.")
    return status, found, data


def call_json(url: str, *, service: str, payload: Any = None, **kw: Any) -> Any:
    headers = {"Accept": "application/json", "User-Agent": "growth-os-agent", **kw.pop("headers", {})}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    _, _, data = call(url, service=service, headers=headers, body=body, **kw)
    try:
        return json.loads(data or b"null")
    except ValueError:
        raise ToolFailure("bad_response", f"{service} did not return JSON.") from None
