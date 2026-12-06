"""Telegram publishing: many destinations per bot, encrypted tokens, real permission checks.

WHAT THIS ADDS OVER `connectors.publish_telegram`.

That function is unchanged and stays as the single-destination path for targets created before
destinations existed. It has three limits this module removes:

  * **One chat.** It reads `social_accounts.external_id`, so one organisation had one channel.
    A bot that serves an announcements channel, a community group and a founders group needed
    three accounts, which made them three credentials in the dashboard when they are one.
  * **One global token.** `TELEGRAM_BOT_TOKEN` is a single environment variable, so two
    organisations on one deployment shared a bot. Part 18 is explicit that this is wrong.
  * **No permission check.** It discovers that the bot cannot post when the post fails. Telegram
    will tell you beforehand, and "the bot is not an administrator of this channel" is a
    different job for the operator than "the token is wrong".

TOKEN RESOLUTION, AND THE MIGRATION PATH.

Three sources, most specific first:

    1. the destination's own `secret_ciphertext`   -- a bot dedicated to one channel
    2. the account's `token_ciphertext`            -- the organisation's bot
    3. TELEGRAM_BOT_TOKEN                          -- the legacy global, still honoured

Both stored forms go through `crypto.py`, so neither is readable from a database dump alone. The
env fallback is last and is kept deliberately: an existing deployment keeps working after this
code lands, and an operator migrates by pasting the token into the account when convenient rather
than during a deploy.

PERMISSION IS CHECKED, NOT ASSUMED.

`verify()` makes three calls: `getMe` for the bot's own identity, `getChat` to confirm the chat
resolves, and `getChatMember` for the bot's status *in that chat*. For a channel it then requires
`can_post_messages`, because `administrator` alone does not grant it -- an admin without that
right is the most common reason a channel publish fails, and it is invisible until it does.

FORMATTING IS REFUSED RATHER THAN MANGLED.

Telegram's MarkdownV2 reserves eighteen characters. A body containing a bare `.` or `-` -- which
ordinary prose contains constantly -- makes Telegram reject the whole message with "can't parse
entities". Two options, and neither silently edits approved text:

  * `telegram_escape` on: the body is escaped, so prose is sent literally under a parse mode that
    is there for a link or a bold heading added elsewhere.
  * `telegram_escape` off with a parse mode set: the body is checked first, and an unescaped
    reserved character is a refusal naming the character and its position.

The default is no parse mode at all, which needs no escaping and cannot be mangled.

MEDIA GROUPS, AND THE FOUR RULES THAT MAKE THEM AWKWARD.

`sendMediaGroup` posts several files as one album. Migration 29 gave an item an ordered asset
list, so there is now something for a group to contain, and `social.assets_of` is where the order
comes from. Four Bot API rules shape the code below, and each one is a wrong album rather than an
error if it is missed:

  * **Two to ten items.** One item is `sendPhoto`, not a group of one; eleven is refused.
  * **Documents and audio do not mix with photos and video.** A group is all photos and videos,
    all documents, or all audio. Telegram rejects a mixture, so it is refused here with an
    explanation instead.
  * **The caption goes on the first item only.** Repeating it puts the same paragraph under every
    picture in the clients.
  * **The reply is an array of messages, not one.** Each gets its own `social_platform_post_data`
    row by sequence, so a retry resumes the same way a thread does, and the first message is the
    one the album's public URL points at.

`parse_mode` belongs on an individual `InputMedia` entry rather than at the top level, which is
the detail most easily got wrong because the single-file methods take it as a form field.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse

from .. import connectors, crypto
from . import (MAX_GROUP_ASSETS, Provider, Readiness, Verdict, assets_of, destination_of,
               mark_posted, pre_publish_block, record_post)

log = logging.getLogger(__name__)

#: Characters MarkdownV2 reserves. Every one must be backslash-escaped in ordinary text.
#: From Telegram's own formatting documentation.
MARKDOWN_V2_RESERVED = r"_*[]()~`>#+-=|{}.!"

#: Caption ceiling on a media message. A text-only message allows far more, which is why the
#: two are different constants rather than one "Telegram limit".
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096

PARSE_MODES = ("", "MarkdownV2", "HTML")


class RateLimited(connectors.ConnectorError):
    """Telegram asked for a wait. `retry_after` is in seconds, from its own response."""

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


# ---------------------------------------------------------------------------------------------
# escaping
# ---------------------------------------------------------------------------------------------

def escape_markdown_v2(text: str) -> str:
    """Escape every character MarkdownV2 reserves.

    Applied to a whole body when `telegram_escape` is on, which is what makes ordinary prose
    safe to send under a parse mode. It escapes *all* reserved characters including backslash,
    so the result is literal: text that went through this renders exactly as written.
    """
    out = []
    for char in text or "":
        if char in MARKDOWN_V2_RESERVED or char == "\\":
            out.append("\\")
        out.append(char)
    return "".join(out)


def escape_html(text: str) -> str:
    """Escape the three characters Telegram's HTML mode treats as markup.

    Only `&`, `<` and `>`; Telegram's HTML subset does not require escaping quotes in text
    content, and escaping them would render `&quot;` visibly.
    """
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


#: A reserved character that is *not* preceded by a backslash. Used to explain a refusal rather
#: than to fix the text, because silently fixing it would publish something unreviewed.
_UNESCAPED = re.compile(r"(?<!\\)([_*\[\]()~`>#+\-=|{}.!])")


def unescaped_markdown_v2(text: str) -> list[tuple[int, str]]:
    """Positions of reserved characters that MarkdownV2 would choke on.

    Returns `(index, character)` pairs. Empty means the text is safe to send as MarkdownV2.
    """
    return [(m.start(), m.group(1)) for m in _UNESCAPED.finditer(text or "")]


# ---------------------------------------------------------------------------------------------
# credentials
# ---------------------------------------------------------------------------------------------

def resolve_token(dest: dict | None, account: dict | None) -> str:
    """The bot token for this destination. Raises `ConnectorError` naming what is missing.

    Order is most specific first -- see the module docstring. Each stored form is decrypted
    through `crypto.py`; a decryption failure is reported rather than falling through to the
    next source, because falling through would publish from the wrong bot.
    """
    if dest and dest.get("secret_ciphertext"):
        try:
            return crypto.decrypt(dest["secret_ciphertext"])
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own bot token and it could not be read: {exc}") \
                from None
    if account and account.get("token_ciphertext"):
        try:
            return crypto.decrypt(account["token_ciphertext"])
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This organisation's Telegram bot token could not be read: {exc}") from None
    token = connectors._env("TELEGRAM_BOT_TOKEN")
    if token:
        return token
    raise connectors.ConnectorError(
        "No Telegram bot token is available. Store one against this organisation's Telegram "
        "account, or against this destination if it has a dedicated bot. TELEGRAM_BOT_TOKEN is "
        "still honoured as a deployment-wide fallback.")


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------

def _call(token: str, method: str, params: dict | None = None, *, timeout: int | None = None,
          body: bytes | None = None, content_type: str = "") -> dict:
    """One Bot API call, with Telegram's own error text preserved and 429 timing kept.

    Telegram answers 200 with `ok: false` for most failures rather than an HTTP error code, so
    the `ok` check below is the real error path and the HTTP mapping in
    `connectors._json_request` is the exception.
    """
    base = connectors._env("TELEGRAM_API_BASE") or "https://api.telegram.org"
    url = f"{base.rstrip('/')}/bot{token}/{method}"
    timeout = timeout or connectors._timeout("TELEGRAM_REQUEST_TIMEOUT_SECONDS", 120)

    if body is None:
        body = urllib.parse.urlencode(params or {}).encode()
        content_type = "application/x-www-form-urlencoded"
    try:
        parsed = connectors._json_request(
            url, method="POST", data=body, platform="Telegram", timeout=timeout,
            headers={"Content-Type": content_type})
    except connectors.ConnectorError as exc:
        raise _explain(str(exc)) from None

    if not parsed.get("ok"):
        description = str(parsed.get("description") or "")
        retry_after = ((parsed.get("parameters") or {}).get("retry_after"))
        if retry_after:
            seconds = max(1.0, min(float(retry_after), 900.0))
            raise RateLimited(
                f"Telegram rate-limited this request and asked for {seconds:.0f}s. The approval "
                f"stands; the retry is scheduled after the window rather than immediately.",
                seconds)
        raise _explain(f"Telegram refused the request: {connectors._short(description)}")
    return parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed


def _explain(message: str) -> connectors.ConnectorError:
    """Add the setup step to the two failures that always mean the same thing.

    Telegram's own wording for both is accurate and useless to an operator who does not already
    know that a bot must be promoted. Appending the fix is the difference between a red cross and
    a task somebody can do.
    """
    lowered = message.lower()
    if "not enough rights" in lowered or "chat not found" in lowered \
            or "bot is not a member" in lowered:
        message += (" Add the bot to the chat as an administrator with permission to post "
                    "messages. For a channel, 'Post Messages' is a separate right from being an "
                    "administrator.")
    return connectors.ConnectorError(message)


# ---------------------------------------------------------------------------------------------
# readiness and verification
# ---------------------------------------------------------------------------------------------

def readiness() -> Readiness:
    """Whether Telegram may be published to, and what is missing when it may not.

    Deliberately *not* gated on `TELEGRAM_BOT_TOKEN` being set, which is what
    `connectors.readiness("telegram")` requires: a deployment that stores per-organisation tokens
    has no global token and is nonetheless ready. So the switch is checked here and the token is
    resolved per destination at publish time, where the refusal can name the destination.
    """
    if not connectors._flag("TELEGRAM_PUBLISH_ENABLED", False):
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Telegram is switched off. Set "
                    "TELEGRAM_PUBLISH_ENABLED=true once a bot token is stored. Approved content "
                    "waits; nothing is lost by leaving it off."))
    has_global = bool(connectors._env("TELEGRAM_BOT_TOKEN"))
    if not has_global and not crypto.available():
        return Readiness(
            ok=False, mode="",
            detail=("No deployment-wide TELEGRAM_BOT_TOKEN is set, and per-organisation tokens "
                    "are stored encrypted but no encryption key is configured. "
                    + crypto.unavailable_reason()))
    return Readiness(
        ok=True,
        mode="bot-global" if has_global else "bot-per-org",
        detail=("A deployment-wide bot token is configured; a destination or account with its "
                "own stored token overrides it." if has_global else
                "Per-organisation bot tokens are stored encrypted. Each destination resolves "
                "its own, and a destination with none is refused by name."))


def mode() -> str:
    if not connectors._flag("TELEGRAM_PUBLISH_ENABLED", False):
        return "disabled"
    return "bot-global" if connectors._env("TELEGRAM_BOT_TOKEN") else "bot-per-org"


def verify(dest: dict) -> Verdict:
    """Confirm the bot exists, the chat resolves, and the bot may actually post there.

    Three calls, because they fail for three different reasons and an operator needs to know
    which: a bad token, a wrong chat id, or a bot that is in the chat without the right to post.
    """
    ready = readiness()
    if not ready.ok:
        return Verdict(status="unverified", detail=ready.detail)

    from ..db import one
    account = one("SELECT * FROM social_accounts WHERE id = %s", (dest["social_account_id"],))
    try:
        token = resolve_token(dest, account)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    try:
        me = _call(token, "getMe")
    except connectors.ConnectorError as exc:
        return Verdict(status="revoked" if "credential" in str(exc).lower() else "unverified",
                       detail=f"getMe failed, so the token itself is not usable. {exc}")
    bot_id = me.get("id")
    bot_name = me.get("username") or ""

    chat_id = dest["external_destination_id"]
    try:
        chat = _call(token, "getChat", {"chat_id": chat_id})
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission",
                       detail=(f"The bot @{bot_name} is valid but could not read {chat_id}. "
                               f"{exc}"),
                       metadata={"bot": bot_name})

    chat_type = str(chat.get("type") or "")
    try:
        member = _call(token, "getChatMember", {"chat_id": chat_id, "user_id": bot_id})
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission",
                       detail=f"The chat resolves but the bot's membership could not be read. "
                              f"{exc}",
                       metadata={"bot": bot_name, "chat_type": chat_type})

    status = str(member.get("status") or "")
    permissions = []
    if status == "administrator":
        permissions = sorted(k for k, v in member.items()
                             if k.startswith("can_") and v is True)

    metadata = {"bot": bot_name, "chat_type": chat_type,
                "chat_title": chat.get("title") or chat.get("username") or "",
                "bot_status": status}

    if status in ("left", "kicked"):
        return Verdict(status="needs_permission",
                       detail=(f"The bot @{bot_name} is not in {chat_id} ({status}). Add it to "
                               f"the chat first."),
                       metadata=metadata)

    # A channel needs the explicit posting right. `administrator` alone does not grant it, and
    # that is the single most common reason a channel publish fails.
    if chat_type == "channel":
        if status != "administrator":
            return Verdict(
                status="needs_permission",
                detail=(f"The bot @{bot_name} is '{status}' in this channel. A channel post "
                        f"requires administrator with 'Post Messages'."),
                metadata=metadata)
        if not member.get("can_post_messages"):
            return Verdict(
                status="needs_permission",
                detail=(f"The bot @{bot_name} is an administrator of this channel but does not "
                        f"have 'Post Messages'. That is a separate right; grant it in the "
                        f"channel's administrator settings."),
                permissions=tuple(permissions),
                metadata=metadata)

    return Verdict(
        status="active",
        detail=(f"@{bot_name} can post to {metadata['chat_title'] or chat_id} "
                f"({chat_type}, bot is {status})."),
        permissions=tuple(permissions) or ("send_messages",),
        metadata=metadata)


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def publish(target: dict, dest: dict | None = None) -> dict:
    """Send one approved message to one Telegram chat."""
    ready = readiness()
    if not ready.ok:
        return {"error": ready.detail}

    dest = dest if dest is not None else destination_of(target)
    if dest is None:
        # Pre-destination targets stay on the old single-chat path, which reads the chat from
        # the account. Handing them to `connectors.publish_telegram` keeps that behaviour exactly
        # rather than reimplementing it here and risking a difference.
        return connectors.publish_telegram(target)

    blocked = pre_publish_block(target, dest)
    if blocked:
        # `blocked`, not just an error: the refusal is a rule, not a Telegram fault, so a retry
        # repeats it until a person grants the bot posting rights or confirms the destination.
        return {"error": blocked, "blocked": True}

    from ..db import one
    account = one("SELECT * FROM social_accounts WHERE id = %s", (dest["social_account_id"],))
    try:
        token = resolve_token(dest, account)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    options = _options(target)
    parse_mode = options.get("telegram_parse_mode") or ""
    if parse_mode not in PARSE_MODES:
        return {"error": (f"'{parse_mode}' is not a Telegram parse mode. Use MarkdownV2, HTML, "
                          f"or leave it unset for plain text.")}

    assets = assets_of(target["item_id"])
    limit = CAPTION_LIMIT if assets else TEXT_LIMIT
    try:
        text = _body(target, parse_mode, bool(options.get("telegram_escape")), limit)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}
    if not text and not assets:
        return {"error": "There is nothing to send: no text and no media."}
    if len(assets) > 1:
        refusal = _group_refusal(assets)
        if refusal:
            return {"error": refusal}

    chat_id = dest["external_destination_id"]
    try:
        if not assets:
            results = [_send_text(token, chat_id, text, parse_mode, options)]
        elif len(assets) == 1:
            results = [_send_media(token, chat_id, text, parse_mode, assets[0], options)]
        else:
            results = _send_group(token, chat_id, text, parse_mode, assets, options)
    except RateLimited:
        raise
    except connectors.ConnectorError:
        raise

    ids = [str(reply.get("message_id")) for reply in results if reply.get("message_id")]
    if not ids or len(ids) != len(results):
        return {"error": ("Telegram accepted the request but reported no message id, so this "
                          "cannot be confirmed as published.")}

    chat_type = (dest.get("metadata") or {}).get("chat_type", "")
    for sequence, message_id in enumerate(ids):
        record_post(target, sequence=sequence, provider_post_id=message_id,
                    published_url=_message_url(chat_id, message_id, dest),
                    response_metadata={"chat_id": str(chat_id), "chat_type": chat_type,
                                       "album": len(ids) > 1})
    mark_posted(dest["id"])
    # The first message is what is reported. An album is one post to a reader, its public link
    # addresses the first message, and recording the last would make the URL in the publishing
    # history point into the middle of it.
    url = _message_url(chat_id, ids[0], dest)
    return {"external_post_id": ids[0], "external_url": url, "draft_kind": "internal"}


def _group_refusal(assets: list[dict]) -> str:
    """Why this list cannot be one album, or an empty string when it can.

    Refused before anything is uploaded. The alternative is Telegram rejecting the request after
    four files have been pulled out of storage and pushed over the wire, which costs the same
    refusal plus the transfer.
    """
    if len(assets) > MAX_GROUP_ASSETS:
        return (f"This campaign has {len(assets)} files and a Telegram album holds "
                f"{MAX_GROUP_ASSETS}. Remove some, or split it into more than one campaign.")
    kinds = {asset.get("kind") or "document" for asset in assets}
    visual = kinds <= {"image", "video"}
    if not (visual or kinds == {"audio"} or kinds <= {"document", "subtitle"}):
        return ("Telegram will not put these in one album: a group has to be all photos and "
                "videos, all audio, or all documents. This campaign mixes "
                + ", ".join(sorted(kinds))
                + ". Post the odd one out as its own campaign.")
    return ""


def _input_media_type(asset: dict) -> str:
    """The `InputMedia` discriminator for an asset's kind.

    A subtitle file is a document: Telegram has no subtitle type, and sending a `.vtt` as a
    photo would be rejected.
    """
    return {"image": "photo", "video": "video", "audio": "audio"}.get(
        asset.get("kind") or "document", "document")


def _options(target: dict) -> dict:
    options = target.get("options") or {}
    if isinstance(options, str):
        try:
            options = json.loads(options)
        except ValueError:
            options = {}
    return options if isinstance(options, dict) else {}


def _body(target: dict, parse_mode: str, escape: bool, limit: int) -> str:
    """The text to send, escaped or checked but never silently repaired.

    TWO LIMITS APPLY AND THE STRICTER ONE WINS, WHICH TODAY IS NOT THIS ONE.

    `connectors._text_of` refuses anything over `media.PLATFORM_SPECS["telegram"].text_limit`,
    which is **1024** -- the caption ceiling, chosen there as one conservative number for the
    platform. That is also the limit `publishing.validate_target` enforces at approval, so
    nothing longer can reach this function at all.

    The check below is against the *message* ceiling, which genuinely differs: 1024 for a media
    caption, 4096 for a text message. With the spec at 1024 it can never fire. It is kept
    deliberately, because the moment someone raises the spec to 4096 to allow longer text posts,
    a 2,000-character body attached to an image becomes possible and Telegram would reject it --
    and this is the guard that catches it with an explanation instead.

    Escaping is applied *before* the length check, because an escaped body is longer than the one
    the reviewer approved: `escape_markdown_v2` adds a backslash per reserved character, and
    prose can gain 5% that way. Checking the pre-escape length would let a message through that
    Telegram then refuses.
    """
    text = connectors._text_of(target, "telegram")
    if escape and parse_mode == "MarkdownV2":
        text = escape_markdown_v2(text)
    elif escape and parse_mode == "HTML":
        text = escape_html(text)
    elif parse_mode == "MarkdownV2":
        bad = unescaped_markdown_v2(text)
        if bad:
            index, char = bad[0]
            raise connectors.ConnectorError(
                f"MarkdownV2 reserves {len(MARKDOWN_V2_RESERVED)} characters and this text has "
                f"an unescaped '{char}' at position {index}. Telegram would reject the whole "
                f"message. Either escape it, or set the destination's `telegram_escape` option "
                f"so the body is sent literally.")
    if len(text) > limit:
        raise connectors.ConnectorError(
            f"The message is {len(text)} characters and Telegram accepts {limit} "
            f"{'in a media caption' if limit == CAPTION_LIMIT else 'in a text message'}. "
            f"Shorten this destination's text and approve it again.")
    return text


def _send_text(token: str, chat_id: str, text: str, parse_mode: str, options: dict) -> dict:
    params = {"chat_id": str(chat_id), "text": text}
    if parse_mode:
        params["parse_mode"] = parse_mode
    if options.get("telegram_disable_preview"):
        params["link_preview_options"] = json.dumps({"is_disabled": True})
    if options.get("telegram_silent"):
        params["disable_notification"] = "true"
    return _call(token, "sendMessage", params)


def _send_media(token: str, chat_id: str, caption: str, parse_mode: str, asset: dict,
                options: dict) -> dict:
    """One photo, video or document with the text as its caption.

    The hosted Bot API caps an upload at 50 MB; a self-hosted server raises it, which is why the
    ceiling is lifted when `TELEGRAM_API_BASE` is set rather than being a constant.
    """
    ceiling = 0 if connectors._env("TELEGRAM_API_BASE") else connectors.TELEGRAM_HOSTED_MAX_BYTES
    payload, filename, mime = connectors._fetch_bytes(asset, max_bytes=ceiling,
                                                      platform="Telegram")
    kind = asset.get("kind")
    method, field = (("sendVideo", "video") if kind == "video"
                     else ("sendPhoto", "photo") if kind == "image"
                     else ("sendDocument", "document"))
    fields = {"chat_id": str(chat_id), "caption": caption}
    if parse_mode:
        fields["parse_mode"] = parse_mode
    if kind == "video":
        fields["supports_streaming"] = "true"
    if options.get("telegram_silent"):
        fields["disable_notification"] = "true"
    body, content_type = connectors._multipart(fields, {field: (filename, payload, mime)})
    return _call(token, method, body=body, content_type=content_type)


def _send_group(token: str, chat_id: str, caption: str, parse_mode: str, assets: list[dict],
                options: dict) -> list[dict]:
    """Several files as one album, caption on the first.

    Every file is attached under its own `attach://fileN` name and referenced from the `media`
    JSON array. The alternative -- naming each part after its type, as the single-file methods do
    -- cannot work here, because two photos in one album would both be called `photo` and the
    second would overwrite the first in the form.
    """
    ceiling = 0 if connectors._env("TELEGRAM_API_BASE") else connectors.TELEGRAM_HOSTED_MAX_BYTES
    entries: list[dict] = []
    files: dict[str, tuple[str, bytes, str]] = {}
    for index, asset in enumerate(assets):
        payload, filename, mime = connectors._fetch_bytes(asset, max_bytes=ceiling,
                                                          platform="Telegram")
        name = f"file{index}"
        kind = _input_media_type(asset)
        entry: dict = {"type": kind, "media": f"attach://{name}"}
        if index == 0 and caption:
            # First item only. Telegram renders a caption per item, so repeating it would print
            # the same paragraph under every picture.
            entry["caption"] = caption
            if parse_mode:
                # Per-item, not a top-level form field. This is the difference from `sendPhoto`
                # that is easiest to get wrong, and getting it wrong sends the markup literally.
                entry["parse_mode"] = parse_mode
        if kind == "video":
            entry["supports_streaming"] = True
        entries.append(entry)
        files[name] = (filename, payload, mime)

    fields = {"chat_id": str(chat_id), "media": json.dumps(entries)}
    if options.get("telegram_silent"):
        fields["disable_notification"] = "true"
    body, content_type = connectors._multipart(fields, files)
    replies = _call_list(token, "sendMediaGroup", body=body, content_type=content_type)
    if len(replies) != len(assets):
        # Not an error and not a retry. The album is posted; Telegram simply confirmed fewer
        # messages than files, and re-sending would publish it twice. Record what was confirmed
        # and say so in the log, which is the one place a human can act on it.
        log.warning("telegram: sendMediaGroup returned %d messages for %d files on chat %s",
                    len(replies), len(assets), chat_id)
    return replies


def _call_list(token: str, method: str, *, body: bytes, content_type: str) -> list[dict]:
    """A Bot API call whose `result` is an array of messages rather than one message.

    `_call` unwraps `result` only when it is an object, because every other method here returns
    one. `sendMediaGroup` returns an array, so the envelope arrives intact and the array is read
    out of it here instead of widening `_call`'s return type for every caller.
    """
    reply = _call(token, method, body=body, content_type=content_type)
    result = reply.get("result") if isinstance(reply, dict) else reply
    return [item for item in (result or []) if isinstance(item, dict)]


def _message_url(chat_id: str, message_id, dest: dict) -> str:
    """A public link to the message, where one exists.

    Only a public chat with a username has an addressable `t.me` link. A numeric id is a private
    group, and there is no URL to give -- returning an empty string is correct, and inventing a
    `t.me/c/...` link that only members can open would put a dead link in the publishing history
    for everyone else.
    """
    raw = str(chat_id)
    if raw.startswith("@"):
        return f"https://t.me/{raw.lstrip('@')}/{message_id}"
    username = (dest.get("metadata") or {}).get("chat_title") or ""
    if raw.startswith("-") or raw.isdigit():
        return ""
    return f"https://t.me/{raw}/{message_id}" if raw else ""


PROVIDER = Provider(
    key="telegram",
    label="Telegram",
    publish=publish,
    verify=verify,
    readiness=readiness,
    modes=("bot",),
    many_destinations=True,
    # `metrics` is deliberately absent, which `collect_metrics` reports as unavailable with a
    # reason rather than as zeroes.
    #
    # The Bot API has no method that returns a past message's view count or reactions. Channel
    # view counts exist in the Telegram clients and are not exposed to bots, and there is no
    # `getMessage`. The honest answer is therefore "this platform does not tell us", and the
    # alternative -- reporting 0 views on a channel post that thousands saw -- is the fabricated
    # analytic requirement 12.2 forbids.
)
