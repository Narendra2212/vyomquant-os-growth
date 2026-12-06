"""The Meta Graph layer shared by Facebook Pages, Instagram and Threads.

PROVENANCE AND LICENSING. Written against Meta's own documentation --
https://developers.facebook.com/docs/graph-api/, https://developers.facebook.com/docs/pages-api/,
https://developers.facebook.com/docs/instagram-platform/content-publishing and
https://developers.facebook.com/docs/threads/ -- and not adapted from any existing client. The
endpoints, field names, error codes and limits below are facts stated in that documentation
rather than expression copied from an implementation.

WHY ONE MODULE FOR THREE PLATFORMS, AND WHY NOT ONE PROVIDER.

The three share an error envelope, a throttling vocabulary, a token model and -- for Instagram
and Threads -- a two-call publish. Writing that three times would mean three places to get
Meta's error subcodes wrong. So the HTTP and the credential resolution live here once.

What they do *not* share is the thing that matters to an operator, which is why there are still
three providers above this:

- **Facebook** posts to a Page, in one call, and accepts text alone.
- **Threads** lives on a different host entirely (`graph.threads.net`), on its own `v1.0`
  version track, and publishes in two calls. Text alone is fine.
- **Instagram** is on the Graph host, publishes in two calls, and **cannot post text at all** --
  a caption is a property of a media object, so an Instagram post without an image or video is
  not a thing that exists.

Collapsing those into one provider would mean a `publish` full of branches on platform, which is
exactly the shape `social/__init__.py` introduced the provider contract to avoid.

THE VERSION IS CONFIGURATION, NOT A CONSTANT.

Graph API versions expire roughly two years after release, so a hardcoded version is a deployment
that stops working on a date nobody wrote down. `FB_GRAPH_VERSION` overrides the default, and
the default is stated as "last verified on" rather than "current" because this file cannot know
what Meta shipped yesterday. Check
https://developers.facebook.com/docs/graph-api/changelog/versions when a call starts failing with
an unsupported-version error.

Threads is deliberately **not** versioned from the same variable. It is a separate product on a
separate host with its own track, and pointing it at a Graph version number would produce a 404
that reads like a permissions problem.

WHAT THIS MODULE REFUSES TO DO.

No token minting from a user password, no app-token calls that would let one organisation's
credential read another's, and no silent fallback between credentials. A decryption failure is
reported rather than skipped -- the same rule `social.telegram.resolve_token` states, for the
same reason: falling through publishes from the wrong identity.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from .. import connectors, crypto

log = logging.getLogger(__name__)

#: The Graph host, for Facebook Pages and Instagram.
GRAPH_HOST = "https://graph.facebook.com"

#: Threads' own host. Not the Graph host, and not interchangeable with it -- a Threads call sent
#: to graph.facebook.com answers 404, which reads like a deleted object rather than a wrong base
#: URL and is a genuinely confusing hour to lose.
THREADS_HOST = "https://graph.threads.net"

#: Threads' version track. Independent of the Graph version; see the module docstring.
THREADS_VERSION = "v1.0"

#: Graph version used when `FB_GRAPH_VERSION` is unset.
#:
#: **Last verified against Meta's published version table on 2026-12-06**, where it was listed as
#: released and unexpired. Written as a default rather than a fact for the reason the module
#: docstring gives: this file cannot know the current version, and a version that has expired
#: fails with a message about the version, which is a self-explaining failure.
DEFAULT_GRAPH_VERSION = "v26.0"

#: Error codes Meta uses for throttling. Codes rather than message matching, because the messages
#: are localised and the codes are documented.
#:
#: 4 is the application's own limit, 17 the user's, 32 a Page's, 613 a custom per-endpoint limit.
#: All four mean the same thing to a publisher: wait, do not retry now, and do not treat the
#: approval as failed.
RATE_LIMIT_CODES: frozenset[int] = frozenset({4, 17, 32, 613})

#: Error codes meaning the credential itself is no longer good. Separated from permission errors
#: because the remedy differs: a dead token is reconnected, a missing permission is granted.
#:
#: 190 is the general invalid/expired access token. 102 is a session error, which for a Page
#: token in practice also means reconnect.
AUTH_CODES: frozenset[int] = frozenset({190, 102})

#: Error codes meaning the credential is valid but may not do this. 200 and 10 are permission
#: errors; 3 is an unsupported method, which on a publishing endpoint is almost always a
#: permission the app was never granted rather than a genuinely absent method.
PERMISSION_CODES: frozenset[int] = frozenset({200, 10, 3})

#: How long to wait when Meta throttles without saying for how long. Meta does not return a
#: `retry_after`; it returns usage percentages in `X-App-Usage` and friends. A fixed, generous
#: wait is honest about not knowing rather than guessing a precise number.
DEFAULT_RETRY_SECONDS = 300.0


class RateLimited(connectors.ConnectorError):
    """Meta throttled this request. `retry_after` is in seconds.

    A subclass of `ConnectorError` so existing handling still catches it, carrying the one extra
    field that makes a correct retry possible. Mirrors `social.discord.RateLimited` deliberately:
    two different shapes for the same idea would mean two different retry paths.
    """

    def __init__(self, message: str, retry_after: float = DEFAULT_RETRY_SECONDS):
        super().__init__(message)
        self.retry_after = retry_after


class TokenExpired(connectors.ConnectorError):
    """The access token is invalid or has expired, so this needs reconnecting rather than retrying.

    Its own type because it is the single most common Meta failure in production and the only one
    whose remedy is a person going to a browser. `verify` turns it into a `revoked` verdict, which
    is what makes the destinations page say "reconnect" instead of "try again".
    """


def graph_version() -> str:
    """The Graph version to call, from `FB_GRAPH_VERSION` or the verified default."""
    return connectors._env("FB_GRAPH_VERSION") or DEFAULT_GRAPH_VERSION


def graph_url(path: str, *, host: str = GRAPH_HOST, version: str = "") -> str:
    """One Graph URL. `path` is given without a leading slash or a version."""
    return f"{host}/{version or graph_version()}/{path.lstrip('/')}"


def threads_url(path: str) -> str:
    """One Threads URL, on the Threads host and its own version track."""
    return graph_url(path, host=THREADS_HOST, version=THREADS_VERSION)


def timeout_seconds() -> int:
    try:
        return max(5, int(connectors._env("META_TIMEOUT_SECONDS", "30")))
    except ValueError:
        return 30


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------

def request(url: str, *, method: str = "GET", params: dict | None = None,
            form: dict | None = None, token: str = "", timeout: int | None = None) -> dict:
    """One Meta call, with its error envelope turned into a sentence an operator can act on.

    THE TOKEN GOES IN A HEADER, NOT THE QUERY STRING.

    Every Meta example puts `access_token` in the URL, and it works. It is also how a long-lived
    Page token ends up in an access log, a proxy cache and an exception message. The
    `Authorization: Bearer` form is accepted on all three products, so that is what this uses,
    and `safe.py` never sees a token to redact because one is never in a URL.

    POST BODIES ARE FORM-ENCODED, WITH ONE EXCEPTION HANDLED BY THE CALLER.

    Graph takes `application/x-www-form-urlencoded` for writes, which is what `form` produces.
    Threads' container creation rejects post text supplied as a query parameter, so the text must
    be in the body -- that is why `form` and `params` are separate arguments rather than one dict
    this function decides about.

    `urllib` rather than a new dependency, matching `connectors._json_request` and
    `social.discord._request`. A fourth HTTP style in this codebase would be a fourth place to
    get TLS and timeouts wrong.
    """
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params)}"
    body = urllib.parse.urlencode(form).encode() if form else None
    rq = urllib.request.Request(url, data=body, method=method)
    if body is not None:
        rq.add_header("Content-Type", "application/x-www-form-urlencoded")
    if token:
        rq.add_header("Authorization", f"Bearer {token}")
    rq.add_header("User-Agent",
                  connectors._env("SOCIAL_USER_AGENT") or connectors.DEFAULT_USER_AGENT)
    try:
        with urllib.request.urlopen(rq, timeout=timeout or timeout_seconds()) as response:
            if response.status == 204:
                return {}
            raw = response.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise _error_from(exc) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise connectors.ConnectorError(
            f"Meta could not be reached ({type(exc).__name__}).") from None
    try:
        parsed = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise connectors.ConnectorError(
            "Meta returned a response that is not JSON.") from None
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _error_from(exc: urllib.error.HTTPError) -> connectors.ConnectorError:
    """Map Meta's error envelope to the narrowest exception type that fits.

    Meta answers failures with `{"error": {"message", "type", "code", "error_subcode",
    "fbtrace_id"}}` and a non-2xx status. The *code* is what gets read here rather than the
    message: messages are localised and rewritten, codes are documented and stable.

    `fbtrace_id` is kept in the sentence on purpose. It is the only thing Meta's own support will
    ask for, and an operator who has to reproduce the failure to get it has already lost the
    information.
    """
    detail, payload = "", {}
    try:
        text = (exc.read(8192) or b"").decode("utf-8", "replace")
        detail = connectors._short(text)
        parsed = json.loads(text or "{}")
        if isinstance(parsed, dict):
            payload = parsed.get("error") or {}
    except Exception:                                          # pragma: no cover - defensive
        pass

    message = str(payload.get("message") or "").strip()
    code = payload.get("code")
    subcode = payload.get("error_subcode")
    trace = str(payload.get("fbtrace_id") or "").strip()
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = 0
    tail = (f" (code {code}"
            + (f"/{subcode}" if subcode else "")
            + (f", trace {trace}" if trace else "") + ")") if code or trace else ""

    if code in RATE_LIMIT_CODES:
        return RateLimited(
            f"Meta throttled this request: {message or detail}{tail}. Meta does not say for how "
            f"long, so the retry is scheduled after a fixed wait rather than immediately. The "
            f"approval stands.")
    if code in AUTH_CODES or exc.code == 401:
        return TokenExpired(
            f"Meta rejected the credential: {message or detail}{tail}. A Page or user token has "
            f"expired or been invalidated -- reconnect this account rather than retrying, "
            f"because a retry sends the same dead token.")
    if code in PERMISSION_CODES or exc.code == 403:
        return connectors.ConnectorError(
            f"Meta refused this action: {message or detail}{tail}. The credential is valid but "
            f"lacks a permission for this object. Check the app's granted permissions and that "
            f"the account performing this has a content role on the Page or profile.")
    if exc.code == 404:
        return connectors.ConnectorError(
            f"Meta could not find that object (HTTP 404): {message or detail}{tail}. The id may "
            f"be wrong, the object deleted, or the call sent to the wrong host -- Threads is on "
            f"{THREADS_HOST} and not the Graph host.")
    return connectors.ConnectorError(
        f"Meta refused the request (HTTP {exc.code}): {message or detail}{tail}")


# ---------------------------------------------------------------------------------------------
# credentials
# ---------------------------------------------------------------------------------------------

def resolve_token(dest: dict | None, account: dict | None, *, env_name: str,
                  label: str) -> str:
    """The access token for this destination, most specific source first.

    The order and the no-fallthrough-on-failure rule are `social.telegram.resolve_token`'s, and
    they are repeated rather than shared because the error sentences have to name the platform
    an operator is looking at:

      1. the destination's own `secret_ciphertext`  -- one Page or profile with its own token
      2. the account's `token_ciphertext`           -- the organisation's connected identity
      3. `env_name`                                 -- the deployment-wide fallback

    A decryption failure raises instead of trying the next source. Falling through would publish
    from whichever identity happened to still work, which is worse than not publishing.
    """
    if dest and dest.get("secret_ciphertext"):
        try:
            return crypto.decrypt(dest["secret_ciphertext"])
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own {label} token and it could not be read: "
                f"{exc}") from None
    if account and account.get("token_ciphertext"):
        try:
            return crypto.decrypt(account["token_ciphertext"])
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This organisation's {label} token could not be read: {exc}") from None
    token = connectors._env(env_name)
    if token:
        return token
    raise connectors.ConnectorError(
        f"No {label} access token is available. Connect the account on "
        f"/admin/social/accounts, or store a token against this destination. {env_name} is "
        f"honoured as a deployment-wide fallback.")


# ---------------------------------------------------------------------------------------------
# public media URLs
# ---------------------------------------------------------------------------------------------

def public_media_url(asset: dict, *, ttl_seconds: int = 3600) -> tuple[str, str]:
    """A URL Meta's servers can fetch this asset from, and how it was produced.

    **This is the one requirement that makes Instagram and Threads media different from every
    other connector here.** Discord and Telegram take uploaded bytes. Meta does not: its
    documentation states that media used in a publishing attempt is fetched by Meta and so must
    be hosted somewhere publicly reachable at the time of the attempt. There is no byte-upload
    path for an Instagram image.

    Nothing new is built for this. `creative.source_url_for_asset` already solves it for Vizard,
    which pulls its source over HTTP for the same reason, and it prefers an S3 presigned GET --
    so the bytes go from S3 to Meta and never touch this host -- falling back to the HMAC-signed
    `/media/grant/{asset_id}` route on the local backend.

    The returned URL is a bearer secret for its lifetime and must not be logged, rendered or
    stored. It is returned with its mechanism so a verdict can say which route was used without
    the URL itself appearing anywhere.
    """
    from fastapi import HTTPException

    from .. import creative
    try:
        url, why = creative.source_url_for_asset(asset, ttl_seconds)
    except HTTPException as exc:
        # `creative.grant_url` raises HTTPException, because its other callers are request
        # handlers. A publish provider is not one: `publishing.publish_target` expects a
        # ConnectorError or a refusal dict, and an HTTPException escaping from here would become
        # a 500 on whatever triggered the job rather than a recorded failure on the target.
        raise connectors.ConnectorError(
            f"No publicly reachable URL could be issued for "
            f"{asset.get('filename') or 'media'}, and Meta fetches media rather than accepting "
            f"an upload. {getattr(exc, 'detail', '') or exc}") from None
    if not url:
        raise connectors.ConnectorError(
            f"No publicly reachable URL could be issued for {asset.get('filename') or 'media'}, "
            f"and Meta fetches media rather than accepting an upload. {why}")
    return url, why
