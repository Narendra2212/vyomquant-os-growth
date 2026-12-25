"""Postiz as a publishing relay: one connection that reaches every platform Postiz is connected to.

WHY A RELAY AT ALL.

Every platform's own API is already implemented in this package, and each one needs its own
developer app, review and token: Meta's app review for Instagram and Facebook, TikTok's audit
before a post may be public, Google's verification before a YouTube upload may be public, Reddit's
commercial approval, a paid X tier. Those are weeks of paperwork per platform, not code.

Postiz (https://postiz.com) is a social scheduler that has already been through those reviews for
its own hosted service. An organisation connects its accounts inside Postiz by clicking
"Add channel", and Postiz's public API then accepts posts for any of them. This module sends an
*already approved* target to that API. It is a route, not a second approval system: it is only
ever reached from `publishing.publish_target`, after the compliance gate, exactly like every
other provider here.

LICENSING. Postiz is AGPL-3.0. Nothing here is derived from its source: this module is an HTTP
client of Postiz's public API, which is a separate program, and the endpoint paths and field names
used are interface facts taken from its published command-line client (no code copied). A self-hosted
Postiz is fine too -- point POSTIZ_API_URL at it -- but note a self-hosted Postiz needs its own
developer apps per platform, which is the very thing the hosted service saves.

WHICH ROUTE A TARGET TAKES.

  * A destination imported from Postiz (metadata `via = "postiz"`) always goes through Postiz.
  * A target with no destination goes through Postiz only when the platform's own route is not
    configured and Postiz has a connected channel for that platform.
  * Everything else is untouched: a configured native route keeps working exactly as before.

ONLY THE PLATFORM'S CONFIRMATION COUNTS (requirement 4.9).

Postiz accepts a post and publishes it asynchronously. Accepting is not publishing, so `publish`
waits (POSTIZ_CONFIRM_SECONDS) for Postiz to report the platform's own post id or URL. If that
does not arrive in time the target is returned as failed *with the Postiz post id recorded*, and
`sweep_pending` re-checks it on later ticks. The record is what stops a retry from posting twice:
a target that already has a Postiz post is never sent to Postiz again, only re-checked.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import time
import uuid
from datetime import datetime, timedelta, timezone

from .. import connectors
from ..db import one, q
from . import (Provider, Readiness, Verdict, assets_of, destination_of, posts_of,
               pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

DEFAULT_API = "https://api.postiz.com"

#: Our platform key -> the Postiz channel identifiers that publish there, most specific first.
#: A LinkedIn *page* is preferred over a personal profile for a company account.
IDENTIFIERS: dict[str, tuple[str, ...]] = {
    "x": ("x",),
    "linkedin": ("linkedin-page", "linkedin"),
    "facebook": ("facebook",),
    "instagram": ("instagram", "instagram-standalone"),
    "threads": ("threads",),
    "youtube": ("youtube",),
    "reddit": ("reddit",),
    "tiktok": ("tiktok",),
    "pinterest": ("pinterest",),
    "bluesky": ("bluesky",),
    "mastodon": ("mastodon",),
    "telegram": ("telegram",),
    "discord": ("discord",),
    "devto": ("devto",),
}
# Variants of platforms above that Postiz offers as separate channel types.
IDENTIFIERS["tiktok"] = ("tiktok", "tiktok-business")
IDENTIFIERS["mastodon"] = ("mastodon", "mastodon-custom")

#: Platforms this application reaches only through Postiz: no native API here. Key -> (Postiz
#: identifiers, label). Listmonk is left out on purpose: newsletters go through Growth OS's own
#: listmonk, and sending them twice would be worse than not at all.
POSTIZ_ONLY: dict[str, tuple[tuple[str, ...], str]] = {
    "gmb": (("gmb",), "Google Business Profile"),
    "medium": (("medium",), "Medium"),
    "hashnode": (("hashnode",), "Hashnode"),
    "wordpress": (("wordpress",), "WordPress"),
    "lemmy": (("lemmy",), "Lemmy"),
    "farcaster": (("wrapcast",), "Farcaster"),
    "nostr": (("nostr",), "Nostr"),
    "vk": (("vk",), "VK"),
    "slack": (("slack",), "Slack"),
    "tumblr": (("tumblr",), "Tumblr"),
    "mewe": (("mewe",), "MeWe"),
    "skool": (("skool",), "Skool"),
    "whop": (("whop",), "Whop"),
    "kick": (("kick",), "Kick"),
    "twitch": (("twitch",), "Twitch"),
    "dribbble": (("dribbble",), "Dribbble"),
    "moltbook": (("moltbook",), "Moltbook"),
}
for _key, (_idents, _label) in POSTIZ_ONLY.items():
    IDENTIFIERS[_key] = _idents

PLATFORM_OF: dict[str, str] = {ident: key for key, idents in IDENTIFIERS.items()
                               for ident in idents}

_CACHE: dict = {"at": 0.0, "rows": None, "error": ""}
CACHE_SECONDS = 600


# ---------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------

def api_key() -> str:
    return connectors._env("POSTIZ_API_KEY")


def api_url() -> str:
    return (connectors._env("POSTIZ_API_URL") or DEFAULT_API).rstrip("/")


def enabled() -> bool:
    """Configured and not switched off. On by default once a key is saved."""
    return bool(api_key()) and connectors._flag("POSTIZ_ENABLED", True)


def route_all() -> bool:
    """Publish every approved post through Postiz whenever Postiz has a channel for its
    platform, even where this application has the platform's own keys. Off by default, so an
    installation that never asked for it keeps its native routes."""
    return enabled() and connectors._flag("POSTIZ_ROUTE_ALL", False)


def confirm_seconds() -> int:
    try:
        return max(0, min(600, int(connectors._env("POSTIZ_CONFIRM_SECONDS") or 60)))
    except ValueError:
        return 60


def _headers() -> dict:
    # Postiz's public API takes the bare key in Authorization, without a scheme.
    return {"Authorization": api_key()}


def _call(path: str, **kwargs) -> rest.Reply:
    return rest.call(f"{api_url()}{path}", headers=_headers(), label="Postiz", **kwargs)


# ---------------------------------------------------------------------------------------------
# channels
# ---------------------------------------------------------------------------------------------

def integrations(*, refresh: bool = False, timeout: int = 8) -> list[dict]:
    """Connected Postiz channels. Cached; a failed refresh keeps the last good list."""
    if not enabled():
        return []
    fresh = time.monotonic() - _CACHE["at"] < CACHE_SECONDS
    if _CACHE["rows"] is not None and fresh and not refresh:
        return _CACHE["rows"]
    try:
        body = _call("/public/v1/integrations", timeout=timeout).body
        rows = body.get("data") if isinstance(body.get("data"), list) else \
            body.get("integrations") or []
        _CACHE.update(at=time.monotonic(), rows=[r for r in rows if isinstance(r, dict)],
                      error="")
    except Exception as exc:  # noqa: BLE001 - reported on the setup page, never raised
        _CACHE.update(at=time.monotonic(), error=f"{type(exc).__name__}: {exc}"[:300])
        if _CACHE["rows"] is None:
            _CACHE["rows"] = []
    return _CACHE["rows"]


def last_error() -> str:
    return _CACHE.get("error") or ""


def _usable(row: dict) -> bool:
    return not row.get("disabled") and not row.get("inBetweenSteps") and \
        not row.get("refreshNeeded")


def channels_for(platform: str) -> list[dict]:
    wanted = IDENTIFIERS.get(platform, ())
    rows = [r for r in integrations() if r.get("identifier") in wanted and _usable(r)]
    return sorted(rows, key=lambda r: wanted.index(r.get("identifier")))


def is_postiz_destination(dest: dict | None) -> bool:
    return bool(dest) and (dest.get("metadata") or {}).get("via") == "postiz"


def readiness(platform: str) -> Readiness:
    if not api_key():
        return Readiness(ok=False, mode="", detail=(
            "Not connected to Postiz. Save a Postiz API key under Setup → Postiz relay, then "
            f"connect your {platform} account inside Postiz."))
    if not enabled():
        return Readiness(ok=False, mode="", detail="The Postiz relay is switched off.")
    found = channels_for(platform)
    if not found:
        why = f" (last check: {last_error()})" if last_error() else ""
        return Readiness(ok=False, mode="", detail=(
            f"Postiz is connected but has no {platform} channel{why}. Add it in Postiz "
            "(Add channel), then press 'Import channels from Postiz' on Setup."))
    names = ", ".join(str(r.get("name") or r.get("id")) for r in found[:3])
    return Readiness(ok=True, mode="postiz", detail=f"Posts through Postiz as {names}.")


# ---------------------------------------------------------------------------------------------
# import: one destination per Postiz channel
# ---------------------------------------------------------------------------------------------

def import_channels(org_id: int, user: dict) -> list[str]:
    """Create or refresh an account and an active destination for every Postiz channel.

    The person pressing the button connected these channels to Postiz themselves, so their press
    is the recorded posting confirmation for the organisation's own channels. Reddit is the
    exception the destination gate already enforces: a subreddit is somebody else's community,
    so promotional clearance still has to be recorded separately.
    """
    from . import confirm_posting, create_destination, verify_destination

    done = []
    for row in integrations(refresh=True):
        platform = PLATFORM_OF.get(str(row.get("identifier") or ""))
        if not platform or not _usable(row):
            continue
        ident = str(row.get("id") or "")
        name = str(row.get("name") or ident)[:200]
        account = one("""INSERT INTO social_accounts
                           (org_id, platform, external_id, display_name, status, connected_by,
                            connection_mode)
                         VALUES (%s,%s,%s,%s,'connected',%s,'postiz')
                         ON CONFLICT (org_id, platform, external_id) DO UPDATE
                           SET display_name = EXCLUDED.display_name, status = 'connected',
                               last_error = NULL, connection_mode = 'postiz', updated_at = now()
                       RETURNING *""",
                      (org_id, platform, f"postiz:{ident}", f"{name} (via Postiz)", user["id"]))
        dest = create_destination(
            org_id=org_id, account_id=account["id"], platform=platform,
            external_destination_id=f"postiz:{ident}", destination_name=f"{name} (Postiz)",
            destination_type="profile", connection_mode="api", created_by=user["id"],
            metadata={"via": "postiz", "postiz_id": ident,
                      "identifier": row.get("identifier"), "picture": row.get("picture", "")})
        verify_destination(dest["id"], org_id)
        confirm_posting(dest["id"], org_id, user,
                        note="Connected to Postiz by this organisation; imported from Postiz.")
        done.append(f"{platform}: {name}")
    return done


def verify(dest: dict) -> Verdict:
    ident = (dest.get("metadata") or {}).get("postiz_id") or \
        str(dest.get("external_destination_id") or "").removeprefix("postiz:")
    rows = {str(r.get("id")): r for r in integrations(refresh=True)}
    row = rows.get(ident)
    if row is None:
        return Verdict(status="revoked", detail=(
            "This channel is no longer connected in Postiz. Reconnect it there and import again."
            + (f" ({last_error()})" if last_error() else "")))
    if not _usable(row):
        return Verdict(status="needs_permission", detail=(
            "Postiz reports this channel as disabled or needing to be reconnected. Fix it in "
            "Postiz, then verify again."))
    return Verdict(status="active", detail=f"Connected in Postiz as {row.get('name')}.",
                   permissions=("publish",),
                   metadata={"via": "postiz", "postiz_id": ident,
                             "identifier": row.get("identifier")})


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def _channel_id(target: dict, dest: dict | None) -> str:
    if is_postiz_destination(dest):
        return str((dest.get("metadata") or {}).get("postiz_id") or "")
    found = channels_for(target["platform"])
    return str(found[0].get("id")) if found else ""


def _upload(asset: dict, platform: str) -> str:
    payload, filename, mime = connectors._fetch_bytes(asset, max_bytes=0, platform=platform)
    mime = mime or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    boundary = "----vq" + uuid.uuid4().hex
    safe_name = filename.replace('"', "")
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{safe_name}\"\r\nContent-Type: {mime}\r\n\r\n").encode()
    body = head + payload + f"\r\n--{boundary}--\r\n".encode()
    reply = _call("/public/v1/upload", method="POST", data=body,
                  content_type=f"multipart/form-data; boundary={boundary}", timeout=300).body
    nested = reply.get("data") if isinstance(reply.get("data"), dict) else {}
    path = reply.get("path") or nested.get("path")
    if not path:
        raise connectors.ConnectorError("Postiz accepted the upload but returned no media path.")
    return str(path)


def _override(platform: str) -> dict:
    raw = connectors._env("POSTIZ_SETTINGS_JSON")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value.get(platform) or {} if isinstance(value, dict) else {}


def _settings(target: dict, dest: dict | None, title: str) -> dict:
    """Per-platform settings Postiz needs. Defaults, then POSTIZ_SETTINGS_JSON, then the target."""
    platform = target["platform"]
    opts = target.get("options") or {}
    if isinstance(opts, str):
        try:
            opts = json.loads(opts)
        except ValueError:
            opts = {}
    meta = (dest or {}).get("metadata") or {}
    settings: dict = {}
    if platform == "x":
        settings = {"who_can_reply_post": "everyone"}
    elif platform == "youtube":
        privacy = opts.get("privacy") or connectors._env("YOUTUBE_PRIVACY") or "public"
        settings = {"title": title[:100], "type": privacy,
                    "tags": [{"value": t, "label": t} for t in (target.get("tags") or [])][:15]}
    elif platform == "tiktok":
        settings = {"privacy_level": "PUBLIC_TO_EVERYONE", "duet": False, "stitch": False,
                    "comment": True, "content_posting_method": "DIRECT_POST"}
    elif platform == "instagram":
        settings = {"post_type": "post"}
    elif platform == "reddit" and not meta.get("postiz_settings"):
        sub = (opts.get("subreddit") or meta.get("subreddit")
               or connectors._env("POSTIZ_REDDIT_SUBREDDIT"))
        sub = str(sub or "").strip().strip("/").removeprefix("r/").removeprefix("/r/").strip("/")
        if sub:
            # Postiz validates the subreddit as "/r/<name>".
            settings = {"subreddit": [{"value": {"subreddit": f"/r/{sub}", "title": title[:300],
                                                 "type": "self", "url": "",
                                                 "is_flair_required": False}}]}
    elif platform == "pinterest":
        board = opts.get("board") or meta.get("board") or connectors._env("POSTIZ_PINTEREST_BOARD")
        settings = {"title": title[:100], **({"board": board} if board else {})}
    elif platform == "devto":
        settings = {"title": title[:250]}
    settings.update(_override(platform))
    # A community destination (a subreddit, a Discord channel, a Skool group...) carries the
    # settings that point the post there; "{title}" is filled with this post's title.
    settings.update(_fill_title(meta.get("postiz_settings") or {}, title))
    settings.update(opts.get("postiz_settings") or {})
    return settings


def _fill_title(value, title: str):
    if isinstance(value, dict):
        return {k: _fill_title(v, title) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill_title(v, title) for v in value]
    if value == "{title}":
        return title[:300]
    return value


def _pending(target: dict) -> dict | None:
    for row in posts_of(target["id"]):
        if str(row.get("provider_request_id") or "").startswith("postiz:") and \
                not row.get("provider_post_id"):
            return row
    return None


def _created_id(body: dict) -> str:
    rows = body.get("data") if isinstance(body.get("data"), list) else [body]
    for row in rows:
        if isinstance(row, dict):
            for key in ("postId", "id"):
                if row.get(key):
                    return str(row[key])
    return ""


def post_state(post_id: str) -> dict:
    """{'state', 'url', 'release_id', 'error'} for one Postiz post, or {} when not listed."""
    now = datetime.now(timezone.utc)
    query = (f"startDate={(now - timedelta(days=3)).strftime('%Y-%m-%dT%H:%M:%SZ')}"
             f"&endDate={(now + timedelta(days=3)).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    body = _call(f"/public/v1/posts?{query}").body
    rows = body.get("posts") or body.get("data") or []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str(row.get("id")) == post_id:
            return {"state": str(row.get("state") or row.get("status") or "").upper(),
                    "url": str(row.get("releaseURL") or row.get("releaseUrl") or ""),
                    "release_id": str(row.get("releaseId") or ""),
                    "error": str(row.get("error") or row.get("errorMessage") or "")}
    return {}


def _await(post_id: str, seconds: int) -> dict:
    deadline = time.monotonic() + seconds
    state: dict = {}
    while True:
        try:
            state = post_state(post_id)
        except Exception as exc:  # noqa: BLE001 - a status read failing is not a publish failure
            state = {"state": "", "error": f"status check failed: {exc}"}
        if state.get("state") in ("PUBLISHED", "ERROR") or time.monotonic() >= deadline:
            return state
        time.sleep(6)


def _confirmed(target: dict, record: dict, post_id: str, state: dict, dest: dict | None) -> dict:
    from . import mark_posted
    release = state.get("release_id") or ""
    url = state.get("url") or ""
    external = release if release and release.lower() != "missing" else f"postiz:{post_id}"
    q("""UPDATE social_platform_post_data SET provider_post_id = %s, published_url = %s
          WHERE id = %s""", (external[:200], url[:1000], record["id"]))
    mark_posted((dest or {}).get("id"))
    return {"external_post_id": external, "external_url": url, "draft_kind": "internal"}


def publish(target: dict, dest: dict | None = None) -> dict:
    """Send one approved target through Postiz and wait for the platform's confirmation."""
    if not enabled():
        return {"error": "The Postiz relay is not configured. Save a Postiz API key on Setup."}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}

    record = _pending(target)
    if record is not None:
        # Already handed to Postiz on an earlier attempt: re-check, never re-send.
        post_id = str(record["provider_request_id"]).removeprefix("postiz:")
    else:
        channel = _channel_id(target, dest)
        if not channel:
            return {"error": (f"Postiz has no connected {target['platform']} channel. Add it in "
                              "Postiz and import channels on Setup.")}
        try:
            text = connectors._text_of(target, target["platform"])
            item = one("SELECT title FROM social_content_items WHERE id = %s",
                       (target["item_id"],)) if target.get("item_id") else None
            title = (target.get("title") or (item or {}).get("title") or text[:90]).strip()
            settings = _settings(target, dest, title)
            if target["platform"] == "reddit" and not settings.get("subreddit"):
                return {"error": ("Reddit through Postiz needs a subreddit: set it on the "
                                  "target, on the destination, or as POSTIZ_REDDIT_SUBREDDIT."),
                        "blocked": True}
            assets = assets_of(target["item_id"]) if target.get("item_id") else []
            images = [{"id": uuid.uuid4().hex[:8], "path": _upload(a, target["platform"])}
                      for a in assets[:10]]
        except connectors.ConnectorError as exc:
            return {"error": str(exc)}
        if target["platform"] in ("instagram", "tiktok", "youtube", "pinterest") and not images:
            return {"error": (f"{target['platform']} needs an image or a video; this item has "
                              "no media attached.")}
        body = {"type": "schedule",
                "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "shortLink": False, "tags": [],
                "posts": [{"integration": {"id": channel},
                           "value": [{"content": text, "image": images}],
                           "settings": settings}]}
        try:
            created = _call("/public/v1/posts", method="POST", json_body=body).body
        except connectors.ConnectorError as exc:
            return {"error": f"Postiz refused the post: {exc}"}
        post_id = _created_id(created)
        if not post_id:
            return {"error": "Postiz accepted the request but returned no post id."}
        record = record_post(target, sequence=0, provider_post_id="",
                             provider_request_id=f"postiz:{post_id}",
                             response_metadata={"postiz": created})
        if record is None:      # a concurrent attempt recorded it first
            record = _pending(target)

    state = _await(post_id, confirm_seconds())
    if state.get("state") == "PUBLISHED" or state.get("url") or (
            state.get("release_id") and state.get("release_id") != "missing"):
        return _confirmed(target, record, post_id, state, dest)
    if state.get("state") == "ERROR":
        # Release the record so a deliberate retry sends a fresh post.
        q("UPDATE social_platform_post_data SET provider_request_id = %s WHERE id = %s",
          (f"postiz-failed:{post_id}", record["id"]))
        return {"error": f"Postiz could not publish it: {state.get('error') or 'no reason given'}"}
    return {"error": ("Handed to Postiz (post " + post_id + ") and still publishing. It is "
                      "re-checked automatically; nothing will be posted twice.")}


def _postiz_post_id(target: dict) -> str:
    """The Postiz post id a target was published as, from its publish record."""
    for row in posts_of(target["id"]):
        rid = str(row.get("provider_request_id") or "")
        if rid.startswith("postiz:"):
            return rid.split(":", 1)[1]
    ext = str(target.get("external_post_id") or "")
    return ext.split(":", 1)[1] if ext.startswith("postiz:") else ""


#: Postiz metric labels -> the vocabulary `feedback` reads. Unknown labels are kept, lower-cased.
_LABELS = {"impressions": "impressions", "views": "views", "video views": "views",
           "reach": "reach", "likes": "likes", "reactions": "reactions",
           "comments": "comments", "replies": "comments", "shares": "shares",
           "reposts": "reposts", "retweets": "reposts", "saves": "saves",
           "bookmarks": "saves", "clicks": "clicks", "link clicks": "clicks",
           "engagement": "engagement", "engagements": "engagement"}


def post_metrics(target: dict, dest: dict | None = None):
    """Engagement for a post that was published through Postiz, from Postiz's own analytics.

    Postiz answers `GET /public/v1/analytics/post/{id}` with one series per metric (label plus
    daily data points), or `{"missing": true}` when the platform has not reported a post id yet.
    The largest value of each series is taken: the points are running totals for most
    platforms, and the largest is the latest for those that are not.
    """
    from . import Metrics

    post_id = _postiz_post_id(target)
    if not post_id:
        return Metrics(False, "No Postiz post id is recorded for this destination.")
    if not enabled():
        return Metrics(False, "Postiz is not configured (POSTIZ_API_KEY / POSTIZ_API_URL).")
    try:
        body = _call(f"/public/v1/analytics/post/{post_id}?date=30", timeout=20).body
    except connectors.ConnectorError as exc:
        return Metrics(False, f"Postiz analytics: {exc}")
    if isinstance(body, dict) and body.get("missing"):
        return Metrics(False, "Postiz has no platform post id for this post yet; its analytics "
                              "start once the platform reports one.")
    series = body if isinstance(body, list) else (body.get("data") if isinstance(body, dict)
                                                  else None)
    values: dict[str, int] = {}
    for row in series or []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or row.get("name") or "").strip().lower()
        if not label:
            continue
        points = [p.get("total") if isinstance(p, dict) else p for p in (row.get("data") or [])]
        nums = []
        for p in points:
            try:
                nums.append(int(float(p)))
            except (TypeError, ValueError):
                continue
        if nums:
            values[_LABELS.get(label, label.replace(" ", "_"))] = max(nums)
    if not values:
        return Metrics(False, "Postiz returned no analytics for this post (the platform may not "
                              "expose post-level figures through Postiz).")
    return Metrics(True, "", values)


def route(native: Provider) -> Provider:
    """Wrap a native provider so Postiz destinations, and unconfigured platforms, use Postiz."""
    from dataclasses import replace

    def _native_ready() -> bool:
        return bool(native.readiness is None or native.readiness().ok)

    def _publish(target: dict, dest: dict | None = None) -> dict:
        dest = dest if dest is not None else destination_of(target)
        if is_postiz_destination(dest) or (dest is None and not _native_ready()) or (
                route_all() and channels_for(native.key)):
            return publish(target, dest)
        return native.publish(target, dest)

    def _verify(dest: dict) -> Verdict:
        if is_postiz_destination(dest):
            return verify(dest)
        return native.verify(dest) if native.verify else Verdict(dest["status"], "")

    def _readiness() -> Readiness:
        if route_all():
            relay = readiness(native.key)
            if relay.ok:
                return relay
        own = native.readiness() if native.readiness else Readiness(ok=True, detail="")
        if own.ok:
            return own
        relay = readiness(native.key)
        return relay if relay.ok else own

    def _metrics(target: dict, dest: dict | None = None):
        from . import Metrics
        dest = dest if dest is not None else destination_of(target)
        if is_postiz_destination(dest) or _postiz_post_id(target):
            # Sent through Postiz: Postiz's analytics first, then the platform's own API when
            # the post has a native id and this application holds its own credentials.
            got = post_metrics(target, dest)
            if got.available or not native.metrics:
                return got
            ext = str(target.get("external_post_id") or "")
            if ext and not ext.startswith("postiz:"):
                own = native.metrics(target, dest)
                if own.available:
                    return own
            return got
        return native.metrics(target, dest) if native.metrics else Metrics(False, "")

    return replace(native, publish=_publish, verify=_verify, readiness=_readiness,
                   metrics=_metrics,
                   modes=tuple(dict.fromkeys(native.modes + ("postiz",))))


# The confirmation sweep for asynchronous publishes (this relay and TikTok) lives in
# `social/sweeps.py` as `sweep_unconfirmed`.


def postiz_only_providers() -> list[Provider]:
    """A provider for each platform this application reaches only through Postiz."""
    return [Provider(key=key, label=label, publish=publish, verify=verify,
                     readiness=(lambda k=key: readiness(k)), modes=("postiz",),
                     metrics=post_metrics)
            for key, (_idents, label) in POSTIZ_ONLY.items()]


# ---------------------------------------------------------------------------------------------
# communities: one destination per subreddit, channel, group or forum, inside a Postiz channel
# ---------------------------------------------------------------------------------------------

#: Postiz identifier -> how its communities are found and how a post is pointed at one.
#: `list` is the Postiz tool that lists them (`search` when it takes a search word); `second` is
#: a follow-up list that needs the first choice (Skool labels inside a group, Whop forums inside
#: a company); `manual` means the person types it (an X Community URL). `settings` builds the
#: post settings from the chosen ids and names; "{title}" is the post title at publish time.
COMMUNITIES: dict[str, dict] = {
    "reddit": {"label": "Subreddit", "search": "subreddits", "type": "subreddit",
               "settings": lambda c: {"subreddit": [{"value": {
                   "subreddit": "/r/" + c["name"].strip().strip("/").removeprefix("r/")
                   .removeprefix("/r/").strip("/"),
                   "title": "{title}", "type": "self", "url": "",
                   "is_flair_required": False}}]}},
    "lemmy": {"label": "Community", "search": "subreddits", "type": "group",
              "settings": lambda c: {"subreddit": [{"value": {
                  "subreddit": c["name"], "id": c["id"], "title": "{title}", "url": ""}}]}},
    "wrapcast": {"label": "Channel", "search": "subreddits", "type": "channel",
                 "settings": lambda c: {"subreddit": [{"value": {"id": c["id"]}}]}},
    "discord": {"label": "Channel", "list": "channels", "type": "channel",
                "settings": lambda c: {"channel": c["id"]}},
    "slack": {"label": "Channel", "list": "channels", "type": "channel",
              "settings": lambda c: {"channel": c["id"]}},
    "mewe": {"label": "Group", "list": "groups", "type": "group",
             "settings": lambda c: {"postType": "group", "group": c["id"]}},
    "skool": {"label": "Group", "list": "groups", "type": "group",
              "second": ("label", "Label"),
              "settings": lambda c: {"group": c["id"], "label": c.get("second_id") or "none",
                                     "title": "{title}"}},
    "whop": {"label": "Company", "list": "companies", "type": "group",
             "second": ("experiences", "Forum"),
             "settings": lambda c: {"company": c["id"], "experience": c.get("second_id") or "",
                                    "title": "{title}"}},
    "pinterest": {"label": "Board", "list": "boards", "type": "channel",
                  "settings": lambda c: {"board": c["id"], "title": "{title}"}},
    "x": {"label": "Community URL", "manual": True, "type": "group",
          "pattern": r"^https://x\.com/i/communities/\d+$",
          "settings": lambda c: {"community": c["id"], "who_can_reply_post": "everyone"}},
}


def trigger(channel_id: str, method: str, data: dict | None = None) -> list[dict]:
    """Run one of a channel's Postiz tools (list subreddits, channels, groups...). Returns
    `[{"id", "name"}]`, whatever shape the tool used."""
    body = _call(f"/public/v1/integration-trigger/{channel_id}", method="POST",
                 json_body={"methodName": method, "data": data or {}}, timeout=30).body
    rows = body.get("output", body.get("data", body)) if isinstance(body, dict) else body
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        ident = row.get("id") or row.get("value") or row.get("url")
        name = row.get("name") or row.get("title") or row.get("label") or row.get("url")
        if ident:
            out.append({"id": str(ident), "name": str(name or ident)})
    return out


def community_options(channel_id: str, identifier: str, word: str = "",
                      parent: str = "") -> list[dict]:
    """The communities a channel can post to (or, with `parent`, the second-level choices)."""
    spec = COMMUNITIES.get(identifier)
    if spec is None or spec.get("manual"):
        return []
    if parent:
        method = (spec.get("second") or ("", ""))[0]
        return trigger(channel_id, method, {"id": parent}) if method else []
    if spec.get("search"):
        return trigger(channel_id, spec["search"], {"word": word}) if word.strip() else []
    return trigger(channel_id, spec["list"])


def add_community(org_id: int, user: dict, channel_id: str, *, community_id: str,
                  community_name: str, second_id: str = "", second_name: str = "",
                  promotional_allowed: bool = False) -> dict:
    """Create a destination that posts through one Postiz channel into one community.

    Joining or listing a community is not permission to promote in it, so the destination keeps
    the community gate every other community destination has: `promotional_allowed` records the
    person's statement that the community's rules allow these posts, and without it promotional
    content is held there."""
    import re

    from . import confirm_posting, create_destination, set_community_rules, verify_destination

    row = {str(r.get("id")): r for r in integrations(refresh=True)}.get(str(channel_id))
    if row is None:
        raise ValueError("That channel is not connected in Postiz. Import channels first.")
    identifier = str(row.get("identifier") or "")
    spec = COMMUNITIES.get(identifier)
    platform = PLATFORM_OF.get(identifier)
    if spec is None or platform is None:
        raise ValueError(f"{identifier} channels have no communities to choose from.")
    community_id = (community_id or "").strip()
    community_name = (community_name or community_id).strip()
    if not community_id:
        raise ValueError(f"Choose a {spec['label'].lower()}.")
    if spec.get("pattern") and not re.match(spec["pattern"], community_id):
        raise ValueError("An X Community link looks like https://x.com/i/communities/1234567890.")
    if spec.get("second") and not second_id:
        raise ValueError(f"Choose a {spec['second'][1].lower()} as well.")
    account = one("""SELECT id FROM social_accounts WHERE org_id = %s AND platform = %s
                        AND external_id = %s""", (org_id, platform, f"postiz:{channel_id}"))
    if account is None:
        raise ValueError("Import this channel from Postiz first.")
    choice = {"id": community_id, "name": community_name, "second_id": second_id}
    label = community_name + (f" / {second_name}" if second_name else "")
    dest = create_destination(
        org_id=org_id, account_id=account["id"], platform=platform,
        external_destination_id=f"postiz:{channel_id}:{community_id}:{second_id}"[:300],
        destination_name=f"{label} via {row.get('name') or channel_id} (Postiz)"[:200],
        destination_type=spec["type"], connection_mode="api", created_by=user["id"],
        metadata={"via": "postiz", "postiz_id": str(channel_id), "identifier": identifier,
                  "community": label, "postiz_settings": spec["settings"](choice)})
    verify_destination(dest["id"], org_id)
    confirm_posting(dest["id"], org_id, user,
                    note=f"Chosen from the communities of Postiz channel {row.get('name')}.")
    # A public community gets one post a day at most from here; a channel or group the
    # organisation runs itself is not limited.
    public = identifier in ("reddit", "lemmy", "wrapcast") or platform == "x"
    set_community_rules(dest["id"], org_id, promotional_allowed=bool(promotional_allowed),
                        requires_moderator_approval=False,
                        min_hours_between_posts=24 if public else 0, rules_url="",
                        guidelines="Added from Postiz communities.",
                        allowed_content_types=[])
    return one("SELECT * FROM social_destinations WHERE id = %s", (dest["id"],))
