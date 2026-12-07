"""TikTok publishing through TikTok's own Content Posting API -- no relay, no per-post fee.

PROVENANCE. Written against TikTok for Developers' documentation for Login Kit v2 and the
Content Posting API (Direct Post): `post/publish/creator_info/query`, `post/publish/video/init`,
`post/publish/content/init` and `post/publish/status/fetch`. Not adapted from any client.

WHAT YOU NEED, ONCE.

A TikTok developer app with Login Kit and the Content Posting API (Direct Post) products, the
redirect URI shown on the setup page, and the scopes `user.info.basic`, `video.publish`,
`video.upload`. Connect the account with the "Connect account" button.

THE AUDIT, STATED PLAINLY.

Until TikTok audits the app, every post it makes is visible only to the account owner
(`SELF_ONLY`) -- TikTok enforces that on its side, whatever is requested. So `TIKTOK_PRIVACY`
defaults to SELF_ONLY and the setup page says so; after the audit, set it to PUBLIC_TO_EVERYONE.
The privacy requested is also checked against the options `creator_info` returns for the account,
because TikTok refuses a privacy level the creator cannot use.

HOW MEDIA REACHES TIKTOK.

  * Video: FILE_UPLOAD. The bytes are PUT to the upload URL TikTok issues, in chunks, so no
    public URL and no domain verification are needed.
  * Photos: TikTok only pulls photos from a URL on a domain verified in the developer portal.
    The URL is this application's own signed media link on GROWTH_PUBLIC_URL, so verifying that
    one domain (growth.vyomquant.in) is the only step.

ONLY THE PLATFORM'S CONFIRMATION COUNTS. A publish is reported only after `status/fetch` says
PUBLISH_COMPLETE; the publish id is recorded first so a slow confirmation is re-checked rather
than posted again.
"""
from __future__ import annotations

import logging
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import connectors, crypto, storage
from ..db import one, q
from . import (Metrics, Provider, Readiness, Verdict, assets_of, destination_of, posts_of,
               pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

API = "https://open.tiktokapis.com/v2"
CAPTION_LIMIT = 2200
PHOTO_TITLE_LIMIT = 90
PRIVACY = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")
#: TikTok's documented chunking: a file up to 64 MB may go in one chunk; larger files in chunks
#: of 5-64 MB, the last chunk absorbing the remainder.
SINGLE_CHUNK_MAX = 64 * 1024 * 1024
CHUNK = 10 * 1024 * 1024


def enabled() -> bool:
    return connectors._flag("TIKTOK_ENABLED", False)


def privacy() -> str:
    value = connectors._env("TIKTOK_PRIVACY").upper()
    return value if value in PRIVACY else "SELF_ONLY"


def _account(dest: dict | None, org_id: int | None) -> dict | None:
    if dest and dest.get("social_account_id"):
        row = one("""SELECT * FROM social_accounts WHERE id = %s AND platform = 'tiktok'
                       AND token_ciphertext IS NOT NULL""", (dest["social_account_id"],))
        if row:
            return row
    if org_id:
        return one("""SELECT * FROM social_accounts
                        WHERE org_id = %s AND platform = 'tiktok' AND status = 'connected'
                          AND token_ciphertext IS NOT NULL
                     ORDER BY updated_at DESC LIMIT 1""", (org_id,))
    return None


def _token(dest: dict | None, org_id: int | None) -> str:
    from . import oauth
    account = _account(dest, org_id)
    if account is None:
        raise connectors.ConnectorError(
            "No TikTok account is connected. Press 'Connect account' on Setup → TikTok.")
    try:
        return oauth.access_token(account)
    except oauth.OAuthError as exc:
        raise connectors.ConnectorError(str(exc)) from None


def _post(path: str, token: str, body: dict) -> dict:
    """One API call. TikTok wraps every reply as {data, error:{code,message}}; code 'ok' is OK."""
    reply = rest.call(f"{API}{path}", method="POST", label="TikTok", json_body=body,
                      headers={"Authorization": f"Bearer {token}"}).body
    err = reply.get("error") or {}
    if err and str(err.get("code") or "ok") != "ok":
        raise connectors.ConnectorError(
            f"TikTok refused it ({err.get('code')}): {err.get('message') or ''}".strip())
    return reply.get("data") or {}


def readiness() -> Readiness:
    if not enabled():
        return Readiness(ok=False, mode="", detail=(
            "Publishing to TikTok is switched off. Set TIKTOK_ENABLED=true once the app's client "
            "key and secret are saved and the account is connected."))
    if not crypto.available():
        return Readiness(ok=False, mode="", detail=(
            "TikTok tokens are stored encrypted and no encryption key is configured. "
            + crypto.unavailable_reason()))
    if not (connectors._env("TIKTOK_CLIENT_KEY") and connectors._env("TIKTOK_CLIENT_SECRET")):
        return Readiness(ok=False, mode="",
                         detail="Set TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET.")
    note = ("" if privacy() == "PUBLIC_TO_EVERYONE" else
            " Posts are private (SELF_ONLY) until TikTok audits the app; then set TIKTOK_PRIVACY "
            "to PUBLIC_TO_EVERYONE.")
    return Readiness(ok=True, mode="api",
                     detail="TikTok direct posting is ready (video and photo posts)." + note)


def creator_info(token: str) -> dict:
    return _post("/post/publish/creator_info/query/", token, {})


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled", detail="TikTok publishing is switched off.")
    try:
        info = creator_info(_token(dest, dest.get("org_id")))
    except Exception as exc:  # noqa: BLE001 - the verdict carries the reason
        status = "revoked" if "401" in str(exc) or "access_token" in str(exc) else \
            "needs_permission"
        return Verdict(status=status, detail=str(exc)[:500])
    options = tuple(info.get("privacy_level_options") or ())
    wanted = privacy()
    if options and wanted not in options:
        return Verdict(status="needs_permission", detail=(
            f"This account cannot post with privacy {wanted}; TikTok offers "
            f"{', '.join(options)}. Change TIKTOK_PRIVACY."))
    name = info.get("creator_username") or info.get("creator_nickname") or "the account"
    return Verdict(status="active", detail=f"Posting as @{name}.",
                   permissions=("video.publish",),
                   metadata={"username": info.get("creator_username"),
                             "max_video_seconds": info.get("max_video_post_duration_sec"),
                             "privacy_options": list(options)})


def _put_chunks(upload_url: str, path: Path, size: int, chunk: int, count: int, mime: str):
    with path.open("rb") as handle:
        for index in range(count):
            start = index * chunk
            end = size - 1 if index == count - 1 else start + chunk - 1
            handle.seek(start)
            payload = handle.read(end - start + 1)
            request = urllib.request.Request(upload_url, data=payload, method="PUT")
            request.add_header("Content-Type", mime)
            request.add_header("Content-Range", f"bytes {start}-{end}/{size}")
            request.add_header("Content-Length", str(len(payload)))
            try:
                with urllib.request.urlopen(request, timeout=300) as response:
                    response.read()
            except urllib.error.HTTPError as exc:
                raise connectors.ConnectorError(
                    f"TikTok rejected upload chunk {index + 1}/{count} (HTTP {exc.code}).") from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise connectors.ConnectorError(
                    f"TikTok's upload host could not be reached ({type(exc).__name__}).") from None


def _plan_chunks(size: int) -> tuple[int, int]:
    if size <= SINGLE_CHUNK_MAX:
        return size, 1
    return CHUNK, max(1, size // CHUNK)


def _post_info(caption: str, title_limit: int | None = None) -> dict:
    info = {"privacy_level": privacy(), "disable_duet": False, "disable_comment": False,
            "disable_stitch": False}
    if title_limit:
        info["title"] = caption[:title_limit]
        info["description"] = caption
    else:
        info["title"] = caption
    return info


def _start_video(token: str, asset: dict, caption: str) -> str:
    mime = asset.get("mime") or "video/mp4"
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(storage.fetch_to(asset["storage_key"], Path(tmp) / asset["filename"]))
        size = local.stat().st_size
        chunk, count = _plan_chunks(size)
        data = _post("/post/publish/video/init/", token, {
            "post_info": _post_info(caption),
            "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                            "chunk_size": chunk, "total_chunk_count": count}})
        publish_id, upload_url = data.get("publish_id"), data.get("upload_url")
        if not publish_id or not upload_url:
            raise connectors.ConnectorError("TikTok returned no publish id or upload URL.")
        _put_chunks(upload_url, local, size, chunk, count, mime)
    return str(publish_id)


def _start_photos(token: str, assets: list[dict], caption: str) -> str:
    from .. import creative
    try:
        urls = [creative.grant_url(a["id"], 3600) for a in assets[:35]]
    except Exception as exc:  # noqa: BLE001 - grant_url raises HTTPException without a URL
        raise connectors.ConnectorError(
            "TikTok pulls photos from a verified domain, and no GROWTH_PUBLIC_URL is set to "
            f"serve them from. {getattr(exc, 'detail', exc)}") from None
    data = _post("/post/publish/content/init/", token, {
        "post_info": _post_info(caption, PHOTO_TITLE_LIMIT),
        "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0,
                        "photo_images": urls},
        "post_mode": "DIRECT_POST", "media_type": "PHOTO"})
    if not data.get("publish_id"):
        raise connectors.ConnectorError("TikTok returned no publish id for the photo post.")
    return str(data["publish_id"])


def status(token: str, publish_id: str) -> dict:
    return _post("/post/publish/status/fetch/", token, {"publish_id": publish_id})


def _await(token: str, publish_id: str, seconds: int) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        data = status(token, publish_id)
        if data.get("status") in ("PUBLISH_COMPLETE", "FAILED") or \
                time.monotonic() >= deadline:
            return data
        time.sleep(5)


def _pending(target: dict) -> dict | None:
    for row in posts_of(target["id"]):
        if str(row.get("provider_request_id") or "").startswith("tiktok:") and \
                not row.get("provider_post_id"):
            return row
    return None


def confirm_seconds() -> int:
    try:
        return max(0, min(600, int(connectors._env("TIKTOK_CONFIRM_SECONDS") or 90)))
    except ValueError:
        return 90


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": "Publishing to TikTok is switched off (TIKTOK_ENABLED)."}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}
    try:
        token = _token(dest, target.get("org_id"))
        caption = connectors._text_of(target, "tiktok")
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    record = _pending(target)
    if record is not None:
        publish_id = str(record["provider_request_id"]).removeprefix("tiktok:")
    else:
        assets = assets_of(target["item_id"]) if target.get("item_id") else []
        videos = [a for a in assets if str(a.get("kind") or "").lower() == "video"]
        images = [a for a in assets if str(a.get("kind") or "").lower() in ("image", "photo")]
        try:
            if videos:
                publish_id = _start_video(token, videos[0], caption)
            elif images:
                publish_id = _start_photos(token, images, caption)
            else:
                return {"error": "TikTok needs a video or photos; this item has no media."}
        except connectors.ConnectorError as exc:
            return {"error": str(exc)}
        record = record_post(target, sequence=0, provider_post_id="",
                             provider_request_id=f"tiktok:{publish_id}",
                             response_metadata={"privacy": privacy()}) or _pending(target)

    try:
        data = _await(token, publish_id, confirm_seconds())
    except connectors.ConnectorError as exc:
        return {"error": f"Uploaded to TikTok; the status check failed and is retried: {exc}"}
    state = data.get("status")
    if state == "PUBLISH_COMPLETE":
        ids = data.get("publicaly_available_post_id") or data.get("publicly_available_post_id") \
            or []
        post_id = str(ids[0]) if ids else f"tiktok-publish:{publish_id}"
        username = ((dest or {}).get("metadata") or {}).get("username") or ""
        url = (f"https://www.tiktok.com/@{username}/video/{ids[0]}" if ids and username else "")
        q("""UPDATE social_platform_post_data SET provider_post_id = %s, published_url = %s
              WHERE id = %s""", (post_id[:200], url, record["id"]))
        from . import mark_posted
        mark_posted((dest or {}).get("id"))
        return {"external_post_id": post_id, "external_url": url, "draft_kind": "internal"}
    if state == "FAILED":
        q("UPDATE social_platform_post_data SET provider_request_id = %s WHERE id = %s",
          (f"tiktok-failed:{publish_id}", record["id"]))
        return {"error": f"TikTok could not publish it: {data.get('fail_reason') or 'no reason'}"}
    return {"error": (f"Uploaded to TikTok (publish {publish_id}) and still processing ({state}). "
                      "It is re-checked automatically; nothing will be posted twice.")}


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    return Metrics(False, "TikTok's Display API (video.list scope) is not connected, so "
                          "engagement is not collected here.")


PROVIDER = Provider(key="tiktok", label="TikTok", publish=publish, verify=verify,
                    readiness=readiness, metrics=metrics, modes=("api",),
                    many_destinations=False)

