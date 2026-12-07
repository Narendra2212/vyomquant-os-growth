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

from .. import connectors, jobs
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
PLATFORM_OF: dict[str, str] = {ident: key for key, idents in IDENTIFIERS.items()
                               for ident in idents}

#: Platforms only Postiz reaches in this application (no native provider exists).
RELAY_ONLY: frozenset[str] = frozenset({"tiktok", "pinterest"})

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
    elif platform == "reddit":
        sub = (opts.get("subreddit") or meta.get("subreddit")
               or connectors._env("POSTIZ_REDDIT_SUBREDDIT")).removeprefix("r/").strip("/")
        if sub:
            settings = {"subreddit": [{"value": {"subreddit": sub, "title": title[:300],
                                                 "type": "self", "url": "",
                                                 "is_flair_required": False}}]}
    elif platform == "pinterest":
        board = opts.get("board") or meta.get("board") or connectors._env("POSTIZ_PINTEREST_BOARD")
        settings = {"title": title[:100], **({"board": board} if board else {})}
    elif platform == "devto":
        settings = {"title": title[:250]}
    settings.update(_override(platform))
    settings.update(opts.get("postiz_settings") or {})
    return settings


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


def provider(platform: str, label: str) -> Provider:
    """A relay-only provider, for platforms nothing else here can reach (TikTok, Pinterest)."""
    return Provider(key=platform, label=label, publish=publish, verify=verify,
                    readiness=lambda: readiness(platform), modes=("postiz",),
                    many_destinations=True)


def route(native: Provider) -> Provider:
    """Wrap a native provider so Postiz destinations, and unconfigured platforms, use Postiz."""
    from dataclasses import replace

    def _native_ready() -> bool:
        return bool(native.readiness is None or native.readiness().ok)

    def _publish(target: dict, dest: dict | None = None) -> dict:
        dest = dest if dest is not None else destination_of(target)
        if is_postiz_destination(dest) or (dest is None and not _native_ready()):
            return publish(target, dest)
        return native.publish(target, dest)

    def _verify(dest: dict) -> Verdict:
        if is_postiz_destination(dest):
            return verify(dest)
        return native.verify(dest) if native.verify else Verdict(dest["status"], "")

    def _readiness() -> Readiness:
        own = native.readiness() if native.readiness else Readiness(ok=True, detail="")
        if own.ok:
            return own
        relay = readiness(native.key)
        return relay if relay.ok else own

    def _metrics(target: dict, dest: dict | None = None):
        from . import Metrics
        dest = dest if dest is not None else destination_of(target)
        if is_postiz_destination(dest) or str(target.get("external_post_id") or "").startswith(
                "postiz:"):
            return Metrics(False, "Engagement for posts sent through Postiz is in Postiz's "
                                  "analytics.")
        return native.metrics(target, dest) if native.metrics else Metrics(False, "")

    return replace(native, publish=_publish, verify=_verify, readiness=_readiness,
                   metrics=_metrics if native.metrics else None,
                   modes=tuple(dict.fromkeys(native.modes + ("postiz",))))


# ---------------------------------------------------------------------------------------------
# the confirmation sweep
# ---------------------------------------------------------------------------------------------

def sweep_pending() -> None:
    """Re-check targets handed to Postiz whose confirmation had not arrived. Cheap, idempotent."""
    if not enabled():
        return
    rows = q("""SELECT t.id, t.org_id FROM social_platform_targets t
                  JOIN social_platform_post_data p ON p.target_id = t.id
                 WHERE t.status = 'failed' AND p.provider_request_id LIKE 'postiz:%%'
                   AND p.provider_post_id = '' AND t.updated_at > now() - interval '2 days'
                 LIMIT 50""")
    bucket = datetime.now(timezone.utc).strftime("%Y%m%d%H") + str(
        datetime.now(timezone.utc).minute // 15)
    for row in rows:
        jobs.enqueue("postiz_confirm", {"target_id": row["id"]}, org_id=row["org_id"],
                     idempotency_key=f"postiz-confirm:{row['id']}:{bucket}", max_attempts=1)


@jobs.handler("postiz_confirm")
def confirm_job(job: dict) -> dict:
    """Put a pending target back through the gate; `publish` re-checks instead of re-sending."""
    from .. import publishing
    target_id = int(job["payload"]["target_id"])
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target_id,))
    if target is None or target["status"] != "failed" or _pending(target) is None:
        return {"skipped": target_id}
    publishing.release_publish_key(target_id)
    q("""UPDATE social_platform_targets SET status = 'approved', updated_at = now()
          WHERE id = %s AND status = 'failed'""", (target_id,))
    return publishing.publish_target(target_id)
