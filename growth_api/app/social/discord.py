"""Discord publishing: incoming webhooks and an authorised bot.

PROVENANCE AND LICENSING. Written against Discord's own documentation --
https://discord.com/developers/docs/resources/webhook and
https://discord.com/developers/docs/resources/channel -- and not adapted from Postiz, which is
AGPL-3.0 and whose code is therefore not something this proprietary module may derive from. The
endpoints, field names and limits below are facts stated in that documentation rather than
expression copied from an implementation.

TWO MODES, AND WHY BOTH EXIST.

**Webhook.** An incoming webhook URL is created by a channel administrator in the Discord client
and is, by itself, permission to post to exactly that channel. No OAuth, no bot, no gateway. It is
the right default for announcement channels: the credential is scoped to one channel, so a leaked
webhook cannot reach the rest of the server.

**Bot.** A bot token with `SEND_MESSAGES` in the target channel, used over the REST API. Needed
when one credential must serve many channels, or when the message has to come from the server's
own bot identity rather than a webhook's display name.

Both are REST. Part 6.2 is explicit that an always-connected gateway process must not be run where
REST is sufficient, and for publishing it always is: the gateway exists to *receive* events, and
this module only sends. No privileged intents are requested because none are needed -- a gateway
connection is never opened.

THE ONE REQUEST DETAIL THAT MATTERS MOST.

A webhook POST returns `204 No Content` by default: the message is created and Discord tells you
nothing about it. `publishing.publish_target` marks a target `published` only when a provider
returns a post id, which is requirement 4.9's rule that only the platform's own confirmation
counts. So every webhook POST here carries `?wait=true`, which makes Discord return the created
message object. Without it this provider could never honestly confirm a publication, and a target
would fail despite the message having been sent.

RATE LIMITS.

Discord returns 429 with a JSON body containing `retry_after` in seconds, and sets
`X-RateLimit-Reset-After`. Part 6.3 requires that timing to be respected rather than guessed, so
`_request` captures it and raises `RateLimited`, which carries the number of seconds. The publish
path turns that into a job failure whose retry is scheduled after the window instead of
immediately -- a 429 answered by an instant retry is how an application earns a longer ban.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

from .. import connectors, media
from . import (Metrics, Provider, Readiness, Verdict, destination_of, destination_secret,
               posts_of, pre_publish_block, record_post)

log = logging.getLogger(__name__)

#: Discord's REST base. Pinned to a version, because an unversioned Discord URL is not stable.
API_BASE = "https://discord.com/api/v10"

#: Longest `content` Discord accepts on a message. Documented, and enforced before the call so an
#: over-long post is refused with an explanation rather than by a 400 from the platform.
CONTENT_LIMIT = 2000

#: Embed field ceilings, from the documented embed limits.
EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096

#: Default attachment ceiling for a server with no boost level. **Configuration, not a fact** --
#: the same posture `media.PLATFORM_SPECS` takes about every platform limit. Discord raises this
#: with the server's boost tier, so a deployment posting to a boosted server sets
#: DISCORD_MAX_UPLOAD_BYTES higher rather than editing this line.
DEFAULT_MAX_UPLOAD_BYTES = 8 * 1024 * 1024


class RateLimited(connectors.ConnectorError):
    """Discord asked for a wait. `retry_after` is in seconds, from the platform's own response.

    A subclass of `ConnectorError` so existing handling still catches it, carrying the one extra
    field that makes a correct retry possible.
    """

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _flag(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    return raw in ("1", "true", "yes", "on") if raw else default


def _max_upload_bytes() -> int:
    try:
        return max(1, int(_env("DISCORD_MAX_UPLOAD_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES))))
    except ValueError:
        return DEFAULT_MAX_UPLOAD_BYTES


def enabled() -> bool:
    """Whether Discord may be published to at all. False unless explicitly switched on."""
    return _flag("DISCORD_ENABLED", False)


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------

def _request(url: str, *, method: str = "GET", body: bytes | None = None,
             content_type: str = "", token: str = "", timeout: int = 30) -> dict:
    """One Discord call, with 429 mapped to `RateLimited` and every failure to a sentence.

    `urllib` rather than a new dependency, matching `connectors._json_request`, which this is
    deliberately close to but not shared with: that helper raises a flat `ConnectorError` on 429
    and discards `retry_after`, and keeping Discord's retry timing is the whole point here.

    A 204 is returned as an empty dict rather than an error. That happens on a webhook POST
    without `?wait=true`, which this module never sends, and on a few DELETEs.
    """
    request = urllib.request.Request(url, data=body, method=method)
    if content_type:
        request.add_header("Content-Type", content_type)
    if token:
        request.add_header("Authorization", f"Bot {token}")
    request.add_header("User-Agent",
                       _env("SOCIAL_USER_AGENT") or connectors.DEFAULT_USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status == 204:
                return {}
            raw = response.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        detail = ""
        payload: dict = {}
        try:
            text = (exc.read(8192) or b"").decode("utf-8", "replace")
            detail = connectors._short(text)
            parsed = json.loads(text or "{}")
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:                                     # pragma: no cover - defensive
            pass
        if exc.code == 429:
            # Prefer the body's `retry_after`; fall back to the header; then to a documented-safe
            # default. Never zero, because a zero would make the retry immediate, which is the
            # behaviour the limit exists to stop.
            retry_after = payload.get("retry_after")
            if retry_after is None:
                retry_after = exc.headers.get("X-RateLimit-Reset-After")
            try:
                seconds = float(retry_after)
            except (TypeError, ValueError):
                seconds = 5.0
            seconds = max(1.0, min(seconds, 900.0))
            raise RateLimited(
                f"Discord rate-limited this request and asked for {seconds:.0f}s. The approval "
                f"stands; the retry is scheduled after the window rather than immediately.",
                seconds) from None
        if exc.code in (401, 403):
            raise connectors.ConnectorError(
                f"Discord rejected the credential (HTTP {exc.code}). For a webhook this usually "
                f"means it was deleted in the channel's settings; for a bot it means the bot "
                f"lacks permission in that channel. {detail}") from None
        if exc.code == 404:
            raise connectors.ConnectorError(
                f"Discord could not find that webhook or channel (HTTP 404). It may have been "
                f"deleted, or the id may be wrong. {detail}") from None
        raise connectors.ConnectorError(
            f"Discord refused the request (HTTP {exc.code}). {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise connectors.ConnectorError(
            f"Discord could not be reached ({type(exc).__name__}).") from None
    try:
        parsed = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise connectors.ConnectorError(
            "Discord returned a response that is not JSON.") from None
    return parsed if isinstance(parsed, dict) else {}


def _timeout() -> int:
    try:
        return max(5, int(_env("DISCORD_TIMEOUT_SECONDS", "30")))
    except ValueError:
        return 30


# ---------------------------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------------------------

def readiness() -> Readiness:
    """Whether a Discord publish would be attempted, and the reason when it would not.

    Webhook mode needs no global credential at all -- the webhook URL is stored per destination,
    encrypted -- so Discord can be ready for webhooks while having no bot token. The two are
    reported together because an operator looking at this wants to know which route is live.
    """
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Discord is switched off. Set DISCORD_ENABLED=true once a "
                    "webhook or a bot token is configured. Approved content waits; nothing is "
                    "lost by leaving it off."))
    from .. import crypto
    if not crypto.available():
        return Readiness(
            ok=False, mode="",
            detail=("Discord webhook URLs are credentials and are stored encrypted, and no "
                    "encryption key is configured. " + crypto.unavailable_reason()))
    has_bot = bool(_env("DISCORD_BOT_TOKEN"))
    return Readiness(
        ok=True,
        mode="bot+webhook" if has_bot else "webhook",
        detail=("Webhook destinations are ready. "
                + ("A bot token is also configured, so channels can be driven by the bot."
                   if has_bot else
                   "No DISCORD_BOT_TOKEN is set, so only webhook destinations can publish; "
                   "that is sufficient for announcement channels.")))


def mode() -> str:
    if not enabled():
        return "disabled"
    return "bot+webhook" if _env("DISCORD_BOT_TOKEN") else "webhook"


# ---------------------------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------------------------

def verify(dest: dict) -> Verdict:
    """Check that this destination can actually be posted to, and report what was found.

    Webhook mode: a GET on the webhook URL returns the webhook object when the webhook still
    exists, which also yields the channel and guild ids needed to build a message URL later. The
    GET is the permission check -- a webhook that resolves is a webhook that may post to its
    channel, by construction.

    Bot mode: a GET on the channel. A 403 here is the single most useful diagnostic this provider
    produces, because "the bot is not permitted in this channel" is a different job from "the
    token is wrong" and the operator needs to know which.
    """
    if not enabled():
        return Verdict(status="disabled",
                       detail="Discord publishing is switched off (DISCORD_ENABLED).")

    if dest["connection_mode"] == "webhook":
        try:
            url = destination_secret(dest)
        except Exception as exc:
            return Verdict(status="needs_permission",
                           detail=f"The stored webhook URL could not be read: {exc}")
        try:
            hook = _request(url, timeout=_timeout())
        except RateLimited as exc:
            return Verdict(status="unverified", detail=str(exc))
        except connectors.ConnectorError as exc:
            return Verdict(status="needs_permission", detail=str(exc))
        channel_id = str(hook.get("channel_id") or "")
        guild_id = str(hook.get("guild_id") or "")
        return Verdict(
            status="active",
            detail=(f"Webhook resolves to #{hook.get('name') or channel_id}. It may post to that "
                    f"channel and nowhere else."),
            permissions=("send_messages", "embed_links", "attach_files"),
            metadata={"channel_id": channel_id, "guild_id": guild_id,
                      "webhook_name": hook.get("name") or ""})

    if dest["connection_mode"] != "bot":
        return Verdict(
            status="needs_permission",
            detail=(f"This Discord destination is set to '{dest['connection_mode']}', which is "
                    f"not a Discord route. Reconnect it as a webhook or as a bot."))

    token = _env("DISCORD_BOT_TOKEN")
    if not token:
        return Verdict(status="needs_permission",
                       detail=("This destination is configured for bot mode but no "
                               "DISCORD_BOT_TOKEN is set."))
    channel_id = dest["external_destination_id"]
    try:
        channel = _request(f"{API_BASE}/channels/{urllib.parse.quote(channel_id)}",
                           token=token, timeout=_timeout())
    except RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(
            status="needs_permission",
            detail=(f"{exc} Invite the bot to the server and give it 'Send Messages' in this "
                    f"channel."))
    return Verdict(
        status="active",
        detail=(f"The bot can see #{channel.get('name') or channel_id}. Discord does not report "
                f"send permission on this endpoint, so a first publish is the real proof."),
        permissions=("view_channel",),
        metadata={"channel_id": str(channel.get("id") or channel_id),
                  "guild_id": str(channel.get("guild_id") or ""),
                  "channel_name": channel.get("name") or ""})


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def publish(target: dict, dest: dict | None = None) -> dict:
    """Send one approved message to one Discord channel.

    Reached only from `publishing.publish_target`, which has already established that this target
    is approved, compliant and claimed. Nothing here re-opens any of that; it carries out a
    publication that was already authorised.
    """
    if not enabled():
        return {"error": ("Publishing to Discord is switched off. Set DISCORD_ENABLED=true. The "
                          "approval stands and this destination will publish once it is on.")}

    dest = dest or destination_of(target)
    if dest is None:
        return {"error": ("This Discord target names no destination, so there is nowhere to send "
                          "it. Add a Discord channel on /admin/social/destinations and point the "
                          "destination at it.")}

    # The destination gates: verified, confirmed by a named person, and the frequency window
    # elapsed, plus the duplicate and cross-posting checks. `promotional=False` because a Discord
    # channel is the company's own and the meaningful gate is the confirmation, which this checks
    # either way.
    blocked = pre_publish_block(target, dest)
    if blocked:
        # `blocked`, not just an error. Nothing about Discord is wrong, so a retry would produce
        # this same refusal until a person acts on it. `publishing.publish_target` reads the flag
        # and parks the destination in the `blocked` status instead of `failed`.
        return {"error": blocked, "blocked": True}

    # PERMANENT VERSUS TRANSIENT, AND WHY THE TWO LEAVE THIS FUNCTION DIFFERENTLY.
    #
    # Everything from here to the HTTP call is *shaping*: the text against Discord's limit, the
    # attachment against the size ceiling. A failure in any of it is permanent -- a 2,500
    # character message is still too long on the fourth attempt -- and Part 14 is explicit that a
    # permanent error must not be retried automatically. So these are returned as an `error`
    # dict, which `publishing.publish_target` records as a failure without re-raising, and the job
    # does not retry.
    #
    # A failure in the call itself is transient: a 500, a timeout, a rate limit. Those raise, and
    # `publish_target` marks the target failed *and* re-raises so the job's own backoff schedules
    # another attempt. The distinction is the difference between a destination an operator must go
    # and fix and one that will succeed on its own.
    try:
        text = connectors._text_of(target, "discord")
        if len(text) > CONTENT_LIMIT:
            return {"error": (f"The message is {len(text)} characters and Discord accepts "
                              f"{CONTENT_LIMIT}. Edit this destination's text and approve it "
                              f"again.")}
        asset = connectors._asset_of(target)
        if not text and asset is None:
            return {"error": "There is nothing to send: no text and no media."}
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    payload: dict = {"content": text}

    # An embed is used when the operator asked for one through the target's options, not by
    # default: an embed changes how a message renders in every client, and guessing at that is
    # how a plain announcement becomes a boxed card nobody approved.
    options = target.get("options") or {}
    if isinstance(options, str):
        try:
            options = json.loads(options)
        except ValueError:
            options = {}
    if options.get("discord_embed"):
        payload["embeds"] = [_embed(target, options)]
        # With an embed carrying the body, the plain content would duplicate it.
        payload["content"] = (options.get("discord_content") or "")[:CONTENT_LIMIT]

    # Discord has exactly two routes and they are not interchangeable, so the mode is matched
    # explicitly rather than with an `else`. An earlier version treated anything that was not
    # `webhook` as bot mode, which turned a destination left on the generic default of `api` into
    # a confusing complaint about a missing bot token instead of naming the real problem.
    connection = dest["connection_mode"]
    if connection not in ("webhook", "bot"):
        return {"error": (f"This Discord destination is set to '{connection}', which is not a "
                          f"Discord route. Reconnect it as a webhook, which posts to one channel, "
                          f"or as a bot, which needs Send Messages in the channel.")}

    try:
        if connection == "webhook":
            endpoint, payload = _webhook_endpoint(dest, payload, options)
            token = ""
        else:
            endpoint, token = _bot_endpoint(dest)
        # Built after the mode-specific payload adjustments, because the attachment and the JSON
        # share one multipart body and the JSON must be final before it is serialised.
        body, content_type = _body_for(payload, asset)
    except _Permanent as exc:
        return {"error": str(exc)}
    except connectors.ConnectorError as exc:
        # An oversized attachment is permanent in exactly the way an over-long body is: the file
        # is not going to shrink on a retry.
        return {"error": str(exc)}

    message = _request(endpoint, method="POST", body=body, content_type=content_type,
                       token=token, timeout=_timeout())
    return _confirm(target, dest, message)


class _Permanent(RuntimeError):
    """A refusal the operator must act on, raised internally so one `except` collects them all.

    Never reaches a caller: `publish` converts it to the `{"error": ...}` dict that
    `publishing.publish_target` records without retrying.
    """


def _webhook_endpoint(dest: dict, payload: dict, options: dict) -> tuple[str, dict]:
    """The webhook URL with `?wait=true`, and the payload with the destination's identity applied.

    `?wait=true` is appended so Discord returns the created message and this provider can confirm
    the publication honestly -- see the module docstring. Without it a webhook POST returns 204
    and every publish would be recorded as a failure despite the message having been sent.

    The webhook's display name and avatar come from the destination's metadata, which is Part
    6.1's "configure channel display name" and "associate a webhook avatar". They are sent per
    message because a webhook's stored defaults can only be changed by editing the webhook, which
    needs a permission this application deliberately does not ask for.
    """
    try:
        url = destination_secret(dest)
    except Exception as exc:
        raise _Permanent(f"The stored Discord webhook URL could not be read: {exc}") from None

    metadata = dest.get("metadata") or {}
    if metadata.get("username"):
        payload["username"] = str(metadata["username"])[:80]
    if metadata.get("avatar_url"):
        payload["avatar_url"] = str(metadata["avatar_url"])[:1000]
    # Suppress Discord's own link previews when the operator asked for an embed, so one message
    # does not render both.
    if options.get("discord_suppress_preview"):
        payload["flags"] = 4  # SUPPRESS_EMBEDS

    separator = "&" if "?" in url else "?"
    return f"{url}{separator}wait=true", payload


def _bot_endpoint(dest: dict) -> tuple[str, str]:
    """The channel messages endpoint and the bot token."""
    token = _env("DISCORD_BOT_TOKEN")
    if not token:
        raise _Permanent("This destination publishes through a Discord bot but no "
                         "DISCORD_BOT_TOKEN is configured.")
    channel_id = urllib.parse.quote(dest["external_destination_id"])
    return f"{API_BASE}/channels/{channel_id}/messages", token


def _embed(target: dict, options: dict) -> dict:
    """One embed built from the target's own per-platform text.

    Field ceilings are applied here rather than trusted, because Discord rejects the whole message
    when any one of them is exceeded and the resulting 400 does not say which.
    """
    embed: dict = {
        "title": (target.get("title") or "")[:EMBED_TITLE_LIMIT],
        "description": (target.get("body") or "")[:EMBED_DESCRIPTION_LIMIT],
    }
    url = options.get("discord_url") or options.get("link") or ""
    if url:
        embed["url"] = url[:1000]
    colour = options.get("discord_colour")
    if isinstance(colour, int) and 0 <= colour <= 0xFFFFFF:
        embed["color"] = colour
    return embed


def _body_for(payload: dict, asset: dict | None) -> tuple[bytes, str]:
    """A JSON body, or multipart when there is a file.

    Discord's documented multipart shape is `payload_json` plus `files[n]`, which is why the
    attachment is not simply another field: the JSON has to arrive as one part or the field names
    inside it are not parsed.
    """
    if asset is None:
        return json.dumps(payload).encode("utf-8"), "application/json"
    data, filename, mime = connectors._fetch_bytes(
        asset, max_bytes=_max_upload_bytes(), platform="Discord")
    return connectors._multipart(
        {"payload_json": json.dumps(payload)},
        {"files[0]": (filename, data, mime)})


def _confirm(target: dict, dest: dict, message: dict) -> dict:
    """Turn Discord's message object into the contract `publishing` expects.

    No message id means no confirmation, which means `publish_target` records a failure rather
    than a publication. That is the honest outcome: the message may well have been created, and
    saying "published" without an id would put a post in the history that nobody can open.
    """
    post_id = str(message.get("id") or "")
    if not post_id:
        return {"error": ("Discord accepted the request but returned no message id, so this "
                          "publication cannot be confirmed.")}
    metadata = dest.get("metadata") or {}
    guild_id = str(message.get("guild_id") or metadata.get("guild_id") or "")
    channel_id = str(message.get("channel_id") or metadata.get("channel_id")
                     or dest["external_destination_id"])
    url = (f"https://discord.com/channels/{guild_id}/{channel_id}/{post_id}"
           if guild_id else "")
    record_post(target, sequence=0, provider_post_id=post_id, published_url=url,
                response_metadata={"channel_id": channel_id, "guild_id": guild_id})
    return {"external_post_id": post_id, "external_url": url, "draft_kind": "internal"}


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    """Reaction counts on the published message, which needs the bot.

    Discord has no analytics API. Reactions are the only engagement signal a message carries, and
    reading them means fetching the message, which needs a bot token with
    READ_MESSAGE_HISTORY in that channel.

    **A webhook cannot read.** An incoming webhook URL is permission to write to one channel and
    nothing else, which is exactly what makes it the safer credential -- so for a webhook
    destination this is unavailable, and the reason says why rather than reporting zero
    reactions on a message that may well have many.
    """
    token = _env("DISCORD_BOT_TOKEN")
    if not token:
        return Metrics(False, ("Reading a Discord message needs a bot token with "
                               "READ_MESSAGE_HISTORY; an incoming webhook can only write. Set "
                               "DISCORD_BOT_TOKEN to collect reactions."))

    posts = posts_of(target["id"])
    post_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    channel_id = ((posts[0].get("response_metadata") or {}).get("channel_id") if posts else "") \
        or (dest or {}).get("external_destination_id") or ""
    if not post_id or not channel_id:
        return Metrics(False, "No Discord message or channel id is recorded for this destination.")

    try:
        message = _request(
            f"{API_BASE}/channels/{urllib.parse.quote(str(channel_id))}"
            f"/messages/{urllib.parse.quote(str(post_id))}",
            token=token, timeout=_timeout())
    except RateLimited as exc:
        return Metrics(False, str(exc))
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    reactions = message.get("reactions") or []
    total = sum(int(r.get("count") or 0) for r in reactions if isinstance(r, dict))
    return Metrics(True, values={"reactions": total,
                                 "reaction_kinds": len(reactions),
                                 # Present on a message that has been replied to in a thread.
                                 "thread_replies": int(
                                     (message.get("thread") or {}).get("message_count") or 0)})


PROVIDER = Provider(
    key="discord",
    label="Discord",
    publish=publish,
    verify=verify,
    readiness=readiness,
    metrics=metrics,
    modes=("webhook", "bot"),
    many_destinations=True,
)
