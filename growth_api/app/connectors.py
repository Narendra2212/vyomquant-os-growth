"""Platform connectors: Telegram channels, Reddit communities, X communities.

WHAT THIS FILLS IN, AND WHY THE HOLE WAS DELIBERATE.

`publishing.py` is the approval gate, and its docstring says plainly that "the gate is the
product" and "connectors can arrive later". `publishing.CONNECTORS` has been an empty dict with
one reader, `_dispatch_publish`, which refuses with a message naming the missing credential.
Nothing in `publishing.py` makes a network call. This module is the connectors arriving.

It changes nothing about the gate. A connector is only ever reached from `publish_target`, which
has already refused anything whose status is not `approved` or `scheduled`, has already run the
compliance check twice, and has already claimed the target row as a duplicate guard. Nothing
here can publish; it can only carry out a publication the gate already authorised.

THREE PLATFORMS, CHOSEN BECAUSE THEY NEED NO BROWSER.

Telegram, Reddit and X can all be driven by a credential an operator pastes into the
environment. YouTube and Instagram cannot: both require an interactive OAuth consent screen and
a redirect URI, which is a different piece of work and is why they are absent here rather than
half-present.

CREDENTIALS LIVE IN THE ENVIRONMENT, NOT IN THE DATABASE.

`social_accounts.token_ciphertext` is documented as "Fernet ciphertext over the refresh token",
and no Fernet implementation exists anywhere in this application. Writing one as a side effect
of adding connectors would mean inventing a key-management story -- rotation, where the key
lives, what happens to stored ciphertext when it changes -- and getting any part of that subtly
wrong loses every stored token or, worse, stores them weakly while appearing not to.

So no secret is written to the database by this module. Credentials are environment variables,
every one of them declared in `safe.FIRST_PARTY_SECRET_ENVS` so a value cannot reach a log line.
This is not a workaround: the 015 schema already anticipates it in the comment on that very
column, which says it is "NULL for a platform that authenticates with a long-lived environment
credential instead of a per-account token -- a Telegram bot token is an environment variable, so
a Telegram row holds no secret of its own." All three platforms here work that way.

A `social_accounts` row therefore records *which destination* and *what state*, never a secret:
the channel id, the subreddit, the X user id. That is what `publishing._dispatch_publish` needs
when it checks `target["account_id"]`.

EVERY CONNECTOR IS OFF UNTIL SWITCHED ON, AND X IS OFF HARDEST.

`<PLATFORM>_PUBLISH_ENABLED` defaults to false for all three, so installing this code changes
no behaviour. The reason is not symmetry:

  * Telegram and Reddit are free to post to, so being enabled costs nothing but reach.
  * **X charges per post.** A loop that retried a failed publish would spend real money on each
    attempt. So the X connector additionally refuses unless a per-post rate is configured, runs
    every post past `creative.budget_refusal` before the call, and records the spend in the same
    ledger the creative studio uses. An unpriced X post is refused rather than sent, because the
    one thing this application must never do is spend money it cannot report.

THE POSTURE ON VERIFICATION, STATED PLAINLY.

None of these three has been exercised against the live platform, because that needs credentials
this repository does not have and must not have. What *is* verified is everything that can be
verified without them: the request shaping, the size and length ceilings, the error mapping, the
refusal paths, the cost arithmetic and the idempotency. The vendor round trip is not verified and
this docstring is not going to imply otherwise -- the same posture `vizard.py`, `adobe_express.py`
and `veo.py` already take, and the reason each of those has a smoke test gated behind an
environment variable rather than a mock that proves the mock works.

WHAT A CONNECTOR RETURNS.

`publishing._dispatch_publish` calls `connector(target)` and expects a dict:

    {"external_post_id": str, "external_url": str, "draft_kind": str, "error": str}

`external_post_id` is the contract that matters. `publish_target` marks a target `published`
only when it is present, and `failed` otherwise -- requirement 4.9's rule that only the
platform's own confirmation counts. A connector that cannot confirm must return no id and an
`error` that says why; it must never invent one. `draft_kind` stays `internal` unless the
platform really created a native draft, which none of these three can do.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import creative, media, publishing, storage
from .db import one

log = logging.getLogger(__name__)

#: Platforms this module can drive. Enumerated rather than derived from `media.PLATFORM_SPECS`,
#: because that dict also contains YouTube and Instagram, which need an interactive OAuth
#: consent screen and are therefore not implementable here.
SUPPORTED: tuple[str, ...] = ("telegram", "reddit", "x")

#: Telegram's hosted Bot API refuses an upload over 50 MB. A self-hosted Bot API server raises
#: it, which is why this is a constant with a note rather than a hard rule: an operator running
#: their own server sets `TELEGRAM_API_BASE` and the ceiling moves with it.
TELEGRAM_HOSTED_MAX_BYTES = 50 * 1024 * 1024

#: Reddit requires a descriptive User-Agent and rate-limits generic ones hard. The platform
#: documents the format; sending a default urllib agent is the most common cause of a 429 on a
#: first integration.
DEFAULT_USER_AGENT = "web:vyomquant-growth-os:v1.0 (by /u/vyomquant)"


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _rate(name: str) -> float | None:
    """A USD rate from the environment, or None when unset or unusable.

    None rather than 0.0, and the distinction carries the whole cost story: zero means "this is
    free" and None means "nobody told this system what it costs". `creative._money` renders the
    second as the word "unknown", and the X connector refuses to post on it.
    """
    raw = _env(name)
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _timeout(name: str, default: int) -> int:
    try:
        return max(5, int(_env(name, str(default))))
    except ValueError:
        return default


def enabled(platform: str) -> bool:
    """Whether this platform may be published to at all. False by default for every platform."""
    return _flag(f"{platform.upper()}_PUBLISH_ENABLED", False)


# ---------------------------------------------------------------------------------------------
# readiness, for the dashboard
# ---------------------------------------------------------------------------------------------

def readiness(platform: str) -> tuple[bool, str]:
    """Whether a publish would be attempted, and the reason when it would not.

    Shaped like `video.capabilities()` so the publishing dashboard can render all of them the
    same way. The reason names the variable to set, because "not configured" sends an operator
    to read source code.
    """
    if platform not in SUPPORTED:
        return False, (f"No {platform} connector exists in this application. Telegram, Reddit "
                       f"and X are supported; YouTube and Instagram need an interactive OAuth "
                       f"consent screen, which is separate work.")
    if not enabled(platform):
        return False, (f"Publishing to {platform} is switched off. Set "
                       f"{platform.upper()}_PUBLISH_ENABLED=true once the credentials below are "
                       f"in place. Approved content waits; nothing is lost by leaving it off.")
    return _CHECKS[platform]()


def _telegram_ready() -> tuple[bool, str]:
    if not _env("TELEGRAM_BOT_TOKEN"):
        return False, ("TELEGRAM_BOT_TOKEN is empty. Create a bot with @BotFather, then add the "
                       "bot to the channel as an administrator with permission to post.")
    return True, "Bot token configured. The bot must be an administrator of the target channel."


def _reddit_ready() -> tuple[bool, str]:
    missing = [name for name in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET",
                                 "REDDIT_REFRESH_TOKEN") if not _env(name)]
    if missing:
        return False, (f"{', '.join(missing)} not set. Create a 'web app' at "
                       f"reddit.com/prefs/apps, authorise it once for the posting account with "
                       f"the 'submit' and 'identity' scopes, and keep the refresh token.")
    return True, "Client credentials and a refresh token are configured."


def _x_ready() -> tuple[bool, str]:
    missing = [name for name in ("X_CLIENT_ID", "X_CLIENT_SECRET",
                                 "X_REFRESH_TOKEN") if not _env(name)]
    if missing:
        return False, (f"{', '.join(missing)} not set. X requires OAuth 2.0 with PKCE for new "
                       f"apps; authorise once for the posting account with 'tweet.write', "
                       f"'users.read' and 'offline.access', and keep the refresh token.")
    if _rate("X_USD_PER_POST") is None:
        return False, ("X_USD_PER_POST is not set. X bills per post, and this application "
                       "refuses to spend money it cannot report: set the per-post rate from "
                       "your X API plan so the post appears in the cost ledger and can be "
                       "refused by a budget.")
    return True, "Credentials and a per-post rate are configured."


_CHECKS = {"telegram": _telegram_ready, "reddit": _reddit_ready, "x": _x_ready}


# ---------------------------------------------------------------------------------------------
# shared HTTP
# ---------------------------------------------------------------------------------------------

class ConnectorError(RuntimeError):
    """A publish could not be carried out. The message is operator-facing and names the
    platform and the cause, never a credential."""


def _json_request(url: str, *, method: str = "GET", data: bytes | None = None,
                  headers: dict | None = None, timeout: int = 30,
                  platform: str = "platform") -> dict:
    """One JSON call, with every failure mapped to a sentence an operator can act on.

    Deliberately `urllib` rather than a new dependency: `vizard.py` and `creative.py` already
    make provider calls this way, and the error mapping below is the part that matters anyway.
    """
    request = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    request.add_header("User-Agent", _env("SOCIAL_USER_AGENT") or DEFAULT_USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = (exc.read(4096) or b"").decode("utf-8", "replace")
        except Exception:                                    # pragma: no cover - defensive
            pass
        if exc.code in (401, 403):
            raise ConnectorError(
                f"{platform} rejected the credential (HTTP {exc.code}). The token may have been "
                f"revoked or may lack the posting scope. {_short(body)}") from None
        if exc.code == 429:
            raise ConnectorError(
                f"{platform} rate-limited this request (HTTP 429). The approval stands; retry "
                f"later. {_short(body)}") from None
        raise ConnectorError(
            f"{platform} refused the request (HTTP {exc.code}). {_short(body)}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectorError(
            f"{platform} could not be reached ({type(exc).__name__}).") from None
    try:
        parsed = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise ConnectorError(f"{platform} returned a response that is not JSON.") from None
    if not isinstance(parsed, dict):
        raise ConnectorError(f"{platform} returned a response that is not an object.")
    return parsed


def _short(text: str, limit: int = 300) -> str:
    """A provider's error body, trimmed. Trimmed rather than dropped because the platform's own
    wording is usually the only thing that explains a rejection -- a subreddit rule, a duplicate
    post, a missing flair -- and trimmed because it is going into a database column."""
    flat = " ".join((text or "").split())
    return flat[:limit]


def _multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """Build a multipart/form-data body.

    Hand-built because the alternative is adding an HTTP library for one request shape. The
    boundary is random per call, so a field value that happens to contain a previous boundary
    cannot split the body.
    """
    boundary = "----vq" + secrets.token_hex(16)
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += f"{value}\r\n".encode()
    for name, (filename, payload, mime) in files.items():
        out += f"--{boundary}\r\n".encode()
        out += (f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n').encode()
        out += f"Content-Type: {mime}\r\n\r\n".encode()
        out += payload
        out += b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _account_for_target(target: dict) -> dict | None:
    """The connected destination this target publishes to, or None.

    READ ONLY, deliberately. Writing `social_platform_targets.account_id` belongs to
    `publishing`, which owns that table and is the only module that may decide a target's
    destination; a connector that assigned its own destination would be choosing where to
    publish, which is the approval gate's decision rather than the transport's.

    Falls back to the organisation's connected account for the platform when the target names
    none, because 015 is explicit that a target is created "before an account is necessarily
    connected -- that is the whole point of being able to review without credentials". An item
    approved last week has to reach an account connected today.
    """
    if target.get("account_id"):
        return one("SELECT * FROM social_accounts WHERE id = %s", (target["account_id"],))
    return one("""SELECT * FROM social_accounts
                   WHERE org_id = %s AND platform = %s AND status = 'connected'
                   ORDER BY updated_at DESC LIMIT 1""",
               (target["org_id"], target["platform"]))


def _asset_of(target: dict) -> dict | None:
    """The media asset a target publishes, if any.

    Read through the item rather than the target, because `social_content_items.asset_id` is
    where `publishing.create_item` records it and a target carries per-platform text only.
    """
    row = one("""SELECT a.* FROM social_content_items i
                   JOIN media_assets a ON a.id = i.asset_id
                  WHERE i.id = %s""", (target["item_id"],))
    return row


def _fetch_bytes(asset: dict, *, max_bytes: int, platform: str) -> tuple[bytes, str, str]:
    """An asset's bytes, its filename and its mime, refusing before the download when too big.

    The size check is made against the recorded `bytes` column first so an oversized file is
    refused without being pulled out of storage at all. The post-read check exists because the
    column is written at upload and a storage backend could disagree.
    """
    recorded = int(asset.get("bytes") or 0)
    if max_bytes and recorded > max_bytes:
        raise ConnectorError(
            f"{asset['filename']} is {recorded / 1048576:.1f} MB, over the "
            f"{max_bytes / 1048576:.0f} MB {platform} accepts. Build a smaller variant from the "
            f"media library and publish that instead.")
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        local = storage.fetch_to(asset["storage_key"], Path(tmp) / asset["filename"])
        payload = Path(local).read_bytes()
    if max_bytes and len(payload) > max_bytes:
        raise ConnectorError(
            f"{asset['filename']} is {len(payload) / 1048576:.1f} MB on disk, over the "
            f"{max_bytes / 1048576:.0f} MB {platform} accepts.")
    mime = asset.get("mime") or mimetypes.guess_type(asset["filename"])[0] or \
        "application/octet-stream"
    return payload, asset["filename"], mime


def _text_of(target: dict, platform: str) -> str:
    """The per-platform text, refused rather than truncated when it is over the limit.

    `publishing.validate_target` already refuses to *approve* anything over the limit, so
    reaching here over it means the limit changed after approval. Refusing is right: silently
    truncating would publish something no reviewer saw.
    """
    text = (target.get("body") or "").strip()
    spec = media.PLATFORM_SPECS.get(platform)
    limit = getattr(spec, "text_limit", 0) or 0
    if limit and len(text) > limit:
        raise ConnectorError(
            f"The text is {len(text)} characters and {platform} accepts {limit}. It was within "
            f"the limit when approved, so the limit or the text has changed since. Edit the "
            f"destination's text and approve it again.")
    return text


# ---------------------------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------------------------

def _telegram_base() -> str:
    base = _env("TELEGRAM_API_BASE") or "https://api.telegram.org"
    return base.rstrip("/")


def publish_telegram(target: dict) -> dict:
    """Post to a Telegram channel through the Bot API.

    `sendVideo` with the file attached when the item carries a video, `sendPhoto` for an image,
    `sendMessage` when it is text only. One call either way, which is what makes Telegram the
    cheapest of the three to get right.

    The bot must be an administrator of the channel. Telegram reports that as a 400 with
    "not enough rights", which is mapped below rather than left as a raw provider string,
    because it is the single most likely first-run failure and the fix is in the Telegram UI.
    """
    ok, why = readiness("telegram")
    if not ok:
        return {"error": why}
    account = _account_for_target(target)
    if account is None:
        return {"error": "No Telegram channel is connected."}
    token = _env("TELEGRAM_BOT_TOKEN")
    chat_id = account["external_id"]
    text = _text_of(target, "telegram")
    asset = _asset_of(target)
    timeout = _timeout("TELEGRAM_REQUEST_TIMEOUT_SECONDS", 120)

    try:
        if asset is None:
            url = f"{_telegram_base()}/bot{token}/sendMessage"
            body = urllib.parse.urlencode(
                {"chat_id": chat_id, "text": text or (target.get("title") or ""),
                 "disable_web_page_preview": "false"}).encode()
            parsed = _json_request(url, method="POST", data=body, platform="Telegram",
                                   timeout=timeout,
                                   headers={"Content-Type":
                                            "application/x-www-form-urlencoded"})
        else:
            # The hosted API's 50 MB ceiling applies only to the hosted API. An operator running
            # their own Bot API server sets TELEGRAM_API_BASE, and then the limit is theirs.
            ceiling = 0 if _env("TELEGRAM_API_BASE") else TELEGRAM_HOSTED_MAX_BYTES
            payload, filename, mime = _fetch_bytes(asset, max_bytes=ceiling, platform="Telegram")
            kind = asset.get("kind")
            method, field = (("sendVideo", "video") if kind == "video"
                             else ("sendPhoto", "photo") if kind == "image"
                             else ("sendDocument", "document"))
            data, content_type = _multipart(
                {"chat_id": str(chat_id), "caption": text[:1024],
                 "supports_streaming": "true"},
                {field: (filename, payload, mime)})
            parsed = _json_request(f"{_telegram_base()}/bot{token}/{method}",
                                   method="POST", data=data, platform="Telegram",
                                   timeout=timeout,
                                   headers={"Content-Type": content_type})
    except ConnectorError as exc:
        message = str(exc)
        if "not enough rights" in message.lower() or "chat not found" in message.lower():
            message += (" Add the bot to the channel as an administrator with permission to "
                        "post messages.")
        return {"error": message}

    if not parsed.get("ok"):
        return {"error": f"Telegram refused the post: {_short(str(parsed.get('description')))}"}
    result = parsed.get("result") or {}
    message_id = result.get("message_id")
    if not message_id:
        return {"error": "Telegram accepted the request but reported no message id, so this "
                         "cannot be confirmed as published."}
    username = str(chat_id).lstrip("@")
    external_url = (f"https://t.me/{username}/{message_id}"
                    if not str(chat_id).startswith("-") else "")
    return {"external_post_id": str(message_id), "external_url": external_url,
            "draft_kind": "internal"}


# ---------------------------------------------------------------------------------------------
# Reddit
# ---------------------------------------------------------------------------------------------

def _reddit_token() -> str:
    """A fresh access token from the stored refresh token.

    Fetched per publish rather than cached: a publish is rare, an access token lives an hour,
    and a cache would need invalidation logic whose only purpose is to save one HTTP call on an
    operation that is already uploading a video.
    """
    body = urllib.parse.urlencode({"grant_type": "refresh_token",
                                   "refresh_token": _env("REDDIT_REFRESH_TOKEN")}).encode()
    import base64
    pair = f"{_env('REDDIT_CLIENT_ID')}:{_env('REDDIT_CLIENT_SECRET')}".encode()
    parsed = _json_request(
        "https://www.reddit.com/api/v1/access_token", method="POST", data=body,
        platform="Reddit", timeout=_timeout("REDDIT_REQUEST_TIMEOUT_SECONDS", 60),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + base64.b64encode(pair).decode()})
    token = parsed.get("access_token")
    if not token:
        raise ConnectorError(
            "Reddit did not return an access token. The refresh token may have been revoked; "
            "re-authorise the app for the posting account.")
    return str(token)


def publish_reddit(target: dict) -> dict:
    """Submit to a subreddit.

    A video is uploaded first through Reddit's own media lease (`/api/media/asset.json` returns
    presigned S3 fields, the bytes go straight to S3, and the returned asset URL is submitted
    with `kind=video`). Without an asset it is a self post.

    SUBREDDIT RULES ARE NOT KNOWABLE IN ADVANCE, which `media.PLATFORM_SPECS` already says of
    this platform: "Each subreddit's own rules apply and the API will not tell you in advance."
    A removal for a missing flair, a karma threshold or a posting-frequency rule arrives as a
    successful submit followed by a removal, so a confirmed post id here is not a promise the
    post survived. That is a property of Reddit and is recorded here so nobody reads a green
    status as more than it is.
    """
    ok, why = readiness("reddit")
    if not ok:
        return {"error": why}
    account = _account_for_target(target)
    if account is None:
        return {"error": "No subreddit is connected."}
    subreddit = account["external_id"].lstrip("/").removeprefix("r/")
    title = (target.get("title") or "").strip()[:300]
    if not title:
        return {"error": "Reddit requires a title and this destination has none."}
    text = _text_of(target, "reddit")
    asset = _asset_of(target)
    timeout = _timeout("REDDIT_REQUEST_TIMEOUT_SECONDS", 120)

    try:
        token = _reddit_token()
        headers = {"Authorization": f"Bearer {token}"}
        fields = {"sr": subreddit, "title": title, "api_type": "json",
                  "resubmit": "false", "sendreplies": "true"}
        if asset is not None and asset.get("kind") == "video":
            video_url = _reddit_upload(asset, headers, timeout)
            fields.update({"kind": "video", "url": video_url,
                           "video_poster_url": video_url})
        elif asset is not None and asset.get("kind") == "image":
            fields.update({"kind": "image", "url": _reddit_upload(asset, headers, timeout)})
        else:
            fields.update({"kind": "self", "text": text})
        parsed = _json_request(
            "https://oauth.reddit.com/api/submit", method="POST",
            data=urllib.parse.urlencode(fields).encode(), platform="Reddit", timeout=timeout,
            headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    except ConnectorError as exc:
        return {"error": str(exc)}

    payload = ((parsed.get("json") or {}).get("data") or {})
    errors = (parsed.get("json") or {}).get("errors") or []
    if errors:
        return {"error": f"Reddit refused the submission: {_short(str(errors))}. Subreddit "
                         f"rules are enforced at submit time and are not visible to the API "
                         f"in advance."}
    post_id = payload.get("id") or payload.get("name")
    if not post_id:
        return {"error": "Reddit accepted the request but reported no post id, so this cannot "
                         "be confirmed as published."}
    return {"external_post_id": str(post_id),
            "external_url": payload.get("url") or f"https://reddit.com/r/{subreddit}",
            "draft_kind": "internal"}


def _reddit_upload(asset: dict, headers: dict, timeout: int) -> str:
    """Upload bytes through Reddit's media lease and return the resulting asset URL.

    Two steps by Reddit's design: this application asks for a lease, and the bytes then go to
    S3 directly rather than through Reddit. That is also why the upload cannot be collapsed
    into the submit call.
    """
    payload, filename, mime = _fetch_bytes(
        asset, max_bytes=1024 * 1024 * 1024, platform="Reddit")
    lease = _json_request(
        "https://oauth.reddit.com/api/media/asset.json", method="POST",
        data=urllib.parse.urlencode({"filepath": filename, "mimetype": mime}).encode(),
        platform="Reddit", timeout=timeout,
        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    args = (lease.get("args") or {})
    action = args.get("action") or ""
    if not action:
        raise ConnectorError("Reddit did not return an upload lease for this file.")
    upload_url = action if action.startswith("http") else "https:" + action
    form = {item["name"]: item["value"] for item in (args.get("fields") or [])
            if isinstance(item, dict) and "name" in item}
    body, content_type = _multipart(form, {"file": (filename, payload, mime)})
    request = urllib.request.Request(upload_url, data=body, method="POST")
    request.add_header("Content-Type", content_type)
    request.add_header("User-Agent", _env("SOCIAL_USER_AGENT") or DEFAULT_USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status not in (200, 201, 204):
                raise ConnectorError(
                    f"Reddit's media store refused the upload (HTTP {response.status}).")
    except urllib.error.HTTPError as exc:
        raise ConnectorError(
            f"Reddit's media store refused the upload (HTTP {exc.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectorError(
            f"Reddit's media store could not be reached ({type(exc).__name__}).") from None
    key = form.get("key")
    if not key:
        raise ConnectorError("Reddit's upload lease carried no object key.")
    return f"{upload_url.rstrip('/')}/{key}"


# ---------------------------------------------------------------------------------------------
# X
# ---------------------------------------------------------------------------------------------

def x_post_estimate(text: str) -> float | None:
    """What one X post is expected to cost, or None when no rate is configured.

    Two rates because X's pricing distinguishes a post carrying a link from one that does not,
    and the difference is large enough that averaging them would make a budget meaningless.
    Both come from the environment with no default: this application does not ship a guess at
    another company's price list, and an unpriced post is refused rather than sent.
    """
    plain = _rate("X_USD_PER_POST")
    if plain is None:
        return None
    if "http://" in text or "https://" in text:
        with_link = _rate("X_USD_PER_POST_WITH_LINK")
        if with_link is not None:
            return with_link
    return plain


def publish_x(target: dict) -> dict:
    """Post to X, optionally into a community.

    THE COST GATE IS THE POINT OF THIS FUNCTION. X is the only destination here that charges per
    post, so before any network call it:

      1. refuses unless a per-post rate is configured, so the spend is always reportable;
      2. runs `creative.budget_refusal`, the same ceiling check the creative studio uses, so one
         budget covers generation and distribution rather than two that disagree;
      3. records the spend in `creative_provider_usage` *after* the post is confirmed.

    Recorded after rather than before, which is the opposite of the Vizard chain's order and
    deliberately so: Vizard consumes account minutes at submission whether or not clips come
    back, while X bills a post that was created. Recording a charge for a post X rejected would
    overstate spend, and overstating is still being wrong about money.
    """
    ok, why = readiness("x")
    if not ok:
        return {"error": why}
    account = _account_for_target(target)
    if account is None:
        return {"error": "No X account is connected."}
    text = _text_of(target, "x")
    if not text:
        return {"error": "X requires text and this destination has none."}

    estimate = x_post_estimate(text)
    if estimate is None:
        return {"error": "X_USD_PER_POST is not set, so this post's cost could not be "
                         "determined. It was not sent."}
    refusal = creative.budget_refusal(target["org_id"], "x", None, estimate)
    if refusal:
        return {"error": refusal}

    timeout = _timeout("X_REQUEST_TIMEOUT_SECONDS", 120)
    try:
        token = _x_token()
        payload: dict = {"text": text}
        community = (account.get("scopes") or [])
        community_id = _env("X_COMMUNITY_ID") or next(
            (s.removeprefix("community:") for s in community
             if str(s).startswith("community:")), "")
        if community_id:
            # Posting into a community is a field on the normal create-post call. Followers do
            # not see a community post unless this is asked for explicitly, which is why it is
            # separate and defaults to off.
            payload["community_id"] = community_id
            if _flag("X_COMMUNITY_SHARE_WITH_FOLLOWERS", False):
                payload["share_with_followers"] = True
        parsed = _json_request(
            "https://api.x.com/2/tweets", method="POST",
            data=json.dumps(payload).encode(), platform="X", timeout=timeout,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
    except ConnectorError as exc:
        return {"error": str(exc)}

    data = parsed.get("data") or {}
    post_id = data.get("id")
    if not post_id:
        return {"error": f"X accepted the request but reported no post id, so this cannot be "
                         f"confirmed as published. {_short(str(parsed.get('errors') or ''))}"}

    creative.record_usage(
        org_id=target["org_id"], provider="x", operation_type="post_published",
        request_reference=f"x:target:{target['id']}:post:{post_id}",
        units=1, unit="post", estimated=estimate,
        metadata={"platform": "x", "community": bool(payload.get("community_id"))})
    return {"external_post_id": str(post_id),
            "external_url": f"https://x.com/i/web/status/{post_id}",
            "draft_kind": "internal"}


def _x_token() -> str:
    """A fresh access token from the stored refresh token.

    X rotates the refresh token on every use when `offline.access` is granted, which this
    application cannot persist without the credential store that deliberately does not exist
    here. So the token is used but the rotation is *reported* rather than silently dropped: a
    deployment that hits it must move the credential into a secret store, and saying so is
    better than appearing to work until the token expires.
    """
    import base64
    pair = f"{_env('X_CLIENT_ID')}:{_env('X_CLIENT_SECRET')}".encode()
    body = urllib.parse.urlencode({"grant_type": "refresh_token",
                                   "refresh_token": _env("X_REFRESH_TOKEN")}).encode()
    parsed = _json_request(
        "https://api.x.com/2/oauth2/token", method="POST", data=body, platform="X",
        timeout=_timeout("X_REQUEST_TIMEOUT_SECONDS", 60),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + base64.b64encode(pair).decode()})
    token = parsed.get("access_token")
    if not token:
        raise ConnectorError(
            "X did not return an access token. The refresh token may have been rotated or "
            "revoked; re-authorise the app for the posting account.")
    rotated = parsed.get("refresh_token")
    if rotated and rotated != _env("X_REFRESH_TOKEN"):
        log.warning("X rotated the refresh token. Update X_REFRESH_TOKEN in the environment or "
                    "the next publish will fail; this process cannot persist it.")
    return str(token)


# ---------------------------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------------------------

#: platform -> connector. Separate from `publishing.CONNECTORS` so `register()` is idempotent
#: and so a test can see what *would* be registered without registering it.
IMPLEMENTED = {"telegram": publish_telegram, "reddit": publish_reddit, "x": publish_x}


def register() -> list[str]:
    """Publish the enabled connectors into `publishing.CONNECTORS`.

    Only the *enabled* ones, which is what makes the dashboard's "not connected" state read
    correctly: `_dispatch_publish` treats a missing key as "no connector is configured" and
    says so with the platform's setup note, and that is exactly the right message for a
    platform an operator has not switched on. A connector that was registered but disabled
    would instead produce a refusal from inside the connector, which is a worse message for the
    same situation.

    Returns the platforms registered, so startup can log what is live.
    """
    live = []
    for platform, fn in IMPLEMENTED.items():
        if enabled(platform):
            publishing.CONNECTORS[platform] = fn
            live.append(platform)
        else:
            publishing.CONNECTORS.pop(platform, None)
    return sorted(live)
