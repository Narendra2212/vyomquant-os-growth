"""YouTube publishing: long-form videos and Shorts through the Data API v3 resumable upload.

PROVENANCE. Written against Google's documentation -- https://developers.google.com/youtube/v3/docs/videos/insert
and https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol -- not adapted
from any existing client. `google-api-python-client` is in the worker image, but this uses plain
`urllib` like every other provider so it runs wherever `publish_target` is claimed and its
behaviour on a 308 is written down here rather than inside a library.

CREDENTIALS. An OAuth client (`YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`) and a **refresh token**
for the channel, obtained once through Google's consent screen with the
`https://www.googleapis.com/auth/youtube.upload` scope (plus `youtube.readonly` for verify and
metrics). The refresh token is the destination's encrypted secret, or `YOUTUBE_REFRESH_TOKEN` as a
fallback; each publish exchanges it for a one-hour access token. The destination identifier is
the channel id (`UC...`), and `verify` refuses a token for a different channel -- a mis-stored
token is how a company video lands on a personal channel.

**AN UNAUDITED API PROJECT CAN ONLY UPLOAD PRIVATE VIDEOS.** Google locks every video uploaded by
a project that has not passed its API compliance audit to private, whatever `privacyStatus` says.
That is a property of the Google Cloud project, not something this code can detect before the
first upload, so readiness says it in words and the publish result records the privacy YouTube
actually applied.

THE UPLOAD, AND THE TWO THINGS THAT GO WRONG.

    POST  /upload/youtube/v3/videos?uploadType=resumable   metadata -> session URI (Location)
    PUT   <session URI>  Content-Range: bytes a-b/total     one chunk; 308 until the last
    last chunk answers 200/201 with the video resource      -> the video id

**308 is not a redirect here.** It is "Resume Incomplete", and `urllib`'s redirect handler would
try to follow it. The opener below disables redirects so a 308 surfaces as a status to read.

**The file is never read into memory whole.** A ten-minute 1080p render is hundreds of megabytes
on a 2 GB host. It is fetched to a temporary file and sent in `CHUNK_BYTES` slices (a multiple of
256 KiB, which the protocol requires for every chunk but the last).

SHORTS. YouTube classifies a vertical or square video of three minutes or less as a Short on its
own; there is no separate endpoint. `options.short` adds `#Shorts` to the title when missing,
which is still the documented way to make the intent explicit.

DISCLOSURE. Videos produced by the AI pipeline set `status.containsSyntheticMedia` when
`options.synthetic` is true, which is YouTube's disclosure field for realistic altered or
synthetic content.
"""
from __future__ import annotations

import json
import logging
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .. import connectors, crypto, storage
from . import (Metrics, Provider, Readiness, Verdict, destination_of, destination_secret, meta,
               posts_of, pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3"
#: 8 MiB: a multiple of 256 KiB, as the resumable protocol requires for every non-final chunk.
CHUNK_BYTES = 32 * 256 * 1024
TITLE_LIMIT = 100
DESCRIPTION_LIMIT = 5000
TAGS_CHAR_LIMIT = 500
#: "Education". Configurable because a channel may file under Science & Technology (28).
DEFAULT_CATEGORY = "27"
PRIVACY = ("public", "unlisted", "private")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def enabled() -> bool:
    return connectors._flag("YOUTUBE_ENABLED", False)


def _privacy(options: dict) -> str:
    value = str(options.get("privacy") or connectors._env("YOUTUBE_PRIVACY", "public")).lower()
    return value if value in PRIVACY else "private"


def _connected_account_token(dest: dict | None) -> str:
    """The refresh token stored by the 'Connect account' OAuth flow (social/oauth.py), if any.

    The destination's own account first, then the organisation's most recently connected
    YouTube account, so a channel connected from the setup page works with no pasted token.
    """
    from ..db import one
    row = None
    if dest and dest.get("social_account_id"):
        row = one("""SELECT token_ciphertext FROM social_accounts
                      WHERE id = %s AND platform = 'youtube' AND token_ciphertext IS NOT NULL""",
                  (dest["social_account_id"],))
    if row is None and dest and dest.get("org_id"):
        row = one("""SELECT token_ciphertext FROM social_accounts
                      WHERE org_id = %s AND platform = 'youtube' AND status = 'connected'
                        AND token_ciphertext IS NOT NULL
                   ORDER BY updated_at DESC LIMIT 1""", (dest["org_id"],))
    if row is None:
        return ""
    try:
        return crypto.decrypt(row["token_ciphertext"])
    except crypto.CryptoUnavailable as exc:
        raise connectors.ConnectorError(
            f"The connected YouTube account's token could not be read: {exc}") from None


def _refresh_token(dest: dict | None) -> str:
    if dest and dest.get("secret_ciphertext"):
        try:
            return destination_secret(dest)
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own YouTube refresh token and it could not be read: "
                f"{exc}") from None
    stored = _connected_account_token(dest)
    if stored:
        return stored
    token = connectors._env("YOUTUBE_REFRESH_TOKEN")
    if not token:
        raise connectors.ConnectorError(
            "No YouTube refresh token is available. Authorise the channel once with the "
            "youtube.upload scope and store the refresh token against this destination, or set "
            "YOUTUBE_REFRESH_TOKEN.")
    return token


def access_token(dest: dict | None) -> str:
    """Exchange the refresh token for a short-lived access token."""
    client_id = connectors._env("YOUTUBE_CLIENT_ID")
    secret = connectors._env("YOUTUBE_CLIENT_SECRET")
    if not client_id or not secret:
        raise connectors.ConnectorError(
            "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET must be set: the refresh token can only "
            "be exchanged by the OAuth client that issued it.")
    reply = rest.call(TOKEN_URL, method="POST", label="Google OAuth",
                      content_type="application/x-www-form-urlencoded",
                      data=urllib.parse.urlencode({
                          "client_id": client_id, "client_secret": secret,
                          "refresh_token": _refresh_token(dest),
                          "grant_type": "refresh_token"}).encode())
    token = str(reply.body.get("access_token") or "")
    if not token:
        raise meta.TokenExpired("Google returned no access token for this refresh token. "
                                "Authorise the channel again.")
    return token


def readiness() -> Readiness:
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to YouTube is switched off. Set YOUTUBE_ENABLED=true once an "
                    "OAuth client and a channel refresh token are configured."))
    if not crypto.available():
        return Readiness(ok=False, mode="",
                         detail=("YouTube refresh tokens are stored encrypted and no encryption "
                                 "key is configured. " + crypto.unavailable_reason()))
    if not (connectors._env("YOUTUBE_CLIENT_ID") and connectors._env("YOUTUBE_CLIENT_SECRET")):
        return Readiness(ok=False, mode="",
                         detail="Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET.")
    return Readiness(
        ok=True, mode="api",
        detail=("YouTube uploads are ready (long-form and Shorts). An upload costs 1,600 of the "
                "default 10,000 daily quota units, so about six a day. A Google Cloud project "
                "that has not passed YouTube's API audit can only upload PRIVATE videos."))


def mode() -> str:
    return "api" if enabled() else "disabled"


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled", detail="YouTube publishing is switched off "
                                                   "(YOUTUBE_ENABLED).")
    try:
        token = access_token(dest)
        reply = rest.call(f"{API}/channels?part=snippet&mine=true",
                          headers={"Authorization": f"Bearer {token}"}, label="YouTube").body
    except meta.TokenExpired as exc:
        return Verdict(status="revoked", detail=str(exc))
    except meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    items = reply.get("items") or []
    if not items:
        return Verdict(status="needs_permission",
                       detail="This token belongs to a Google account with no YouTube channel.")
    channel = items[0]
    named = str(dest.get("external_destination_id") or "").strip()
    if named and named != channel.get("id"):
        return Verdict(status="needs_permission",
                       detail=(f"This token belongs to channel {channel.get('id')}, not {named}. "
                               f"Store the token for the channel this destination names."))
    title = (channel.get("snippet") or {}).get("title") or channel.get("id")
    return Verdict(status="active", detail=f"The token resolves to the channel '{title}'.",
                   permissions=("youtube.upload",),
                   metadata={"channel_id": channel.get("id"), "channel_title": title})


def _clean(text: str, limit: int) -> str:
    # YouTube rejects '<' and '>' in titles and descriptions.
    return text.replace("<", "‹").replace(">", "›").strip()[:limit]


def _tags(options: dict) -> list[str]:
    raw = options.get("tags") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    out, used = [], 0
    for tag in raw:
        tag = str(tag).strip().replace("<", "").replace(">", "")
        if not tag or tag in out:
            continue
        cost = len(tag) + (2 if " " in tag else 0) + (1 if out else 0)
        if used + cost > TAGS_CHAR_LIMIT:
            break
        out.append(tag)
        used += cost
    return out


def build_metadata(target: dict) -> dict:
    options = target.get("options") or {}
    title = _clean(target.get("title") or "", TITLE_LIMIT)
    if options.get("short") and "#shorts" not in title.lower():
        title = (title[:TITLE_LIMIT - 8].rstrip() + " #Shorts").strip()
    status = {"privacyStatus": _privacy(options), "selfDeclaredMadeForKids": False,
              "embeddable": True}
    if options.get("synthetic"):
        status["containsSyntheticMedia"] = True
    return {"snippet": {"title": title, "description": _clean(target.get("body") or "",
                                                                DESCRIPTION_LIMIT),
                        "tags": _tags(options),
                        "categoryId": str(options.get("category_id")
                                          or connectors._env("YOUTUBE_CATEGORY_ID")
                                          or DEFAULT_CATEGORY)},
            "status": status}


def _start_session(token: str, metadata: dict, size: int, mime: str) -> str:
    request = urllib.request.Request(
        f"{UPLOAD}/videos?uploadType=resumable&part=snippet,status",
        data=json.dumps(metadata).encode(), method="POST")
    for key, value in {"Authorization": f"Bearer {token}",
                       "Content-Type": "application/json; charset=UTF-8",
                       "X-Upload-Content-Type": mime,
                       "X-Upload-Content-Length": str(size)}.items():
        request.add_header(key, value)
    try:
        with _OPENER.open(request, timeout=rest.timeout_seconds()) as response:
            location = response.headers.get("Location") or ""
    except urllib.error.HTTPError as exc:
        raise _error(exc) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise connectors.ConnectorError(f"YouTube could not be reached ({type(exc).__name__}).")
    if not location:
        raise connectors.ConnectorError("YouTube opened no upload session (no Location header).")
    return location


def _error(exc: urllib.error.HTTPError) -> connectors.ConnectorError:
    try:
        text = (exc.read(4096) or b"").decode("utf-8", "replace")
    except Exception:  # pragma: no cover
        text = ""
    detail = connectors._short(text)
    if exc.code == 401:
        return meta.TokenExpired(f"YouTube rejected the access token (HTTP 401). {detail}")
    if exc.code == 403 and "quota" in text.lower():
        return meta.RateLimited(f"The YouTube daily upload quota is used up. {detail}",
                                retry_after=rest.MAX_RETRY_SECONDS)
    return connectors.ConnectorError(f"YouTube refused the upload (HTTP {exc.code}). {detail}")


def upload_file(session: str, path: Path, size: int, mime: str, token: str) -> dict:
    """Send the file in chunks. Returns the created video resource."""
    offset = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_BYTES)
            end = offset + len(chunk) - 1
            request = urllib.request.Request(session, data=chunk, method="PUT")
            request.add_header("Authorization", f"Bearer {token}")
            request.add_header("Content-Type", mime)
            request.add_header("Content-Range", f"bytes {offset}-{end}/{size}")
            try:
                with _OPENER.open(request, timeout=max(120, rest.timeout_seconds())) as response:
                    raw = response.read(1024 * 1024)
                    return json.loads(raw or b"{}")
            except urllib.error.HTTPError as exc:
                if exc.code != 308:
                    raise _error(exc) from None
                # Resume Incomplete: trust the server's own record of what it has.
                received = exc.headers.get("Range") or ""
                offset = int(received.rsplit("-", 1)[-1]) + 1 if received else 0
                handle.seek(offset)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise connectors.ConnectorError(
                    f"The YouTube upload was interrupted ({type(exc).__name__}). It retries "
                    f"from the start; nothing is public until the upload completes.") from None


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": ("Publishing to YouTube is switched off. Set YOUTUBE_ENABLED=true. The "
                          "approval stands and this destination publishes once it is on.")}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}
    asset = connectors._asset_of(target)
    if asset is None or str(asset.get("kind") or "").lower() != "video":
        return {"error": ("YouTube needs a video. Attach the rendered video to this item and "
                          "approve it again.")}
    metadata = build_metadata(target)
    if not metadata["snippet"]["title"]:
        return {"error": "A YouTube video needs a title. Edit this destination's title."}
    try:
        token = access_token(dest)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    mime = asset.get("mime") or "video/mp4"
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(storage.fetch_to(asset["storage_key"], Path(tmp) / asset["filename"]))
        size = local.stat().st_size
        session = _start_session(token, metadata, size, mime)
        video = upload_file(session, local, size, mime, token)

    video_id = str(video.get("id") or "")
    if not video_id:
        return {"error": "YouTube finished the upload but returned no video id, so this "
                         "publication cannot be confirmed."}
    short = bool((target.get("options") or {}).get("short"))
    url = (f"https://www.youtube.com/shorts/{video_id}" if short
           else f"https://www.youtube.com/watch?v={video_id}")
    applied = ((video.get("status") or {}).get("privacyStatus") or "")
    _set_thumbnail(target, video_id, token)
    record_post(target, sequence=0, provider_post_id=video_id, published_url=url,
                response_metadata={"privacy": applied, "short": short})
    result = {"external_post_id": video_id, "external_url": url, "draft_kind": "native"}
    if applied and applied != metadata["status"]["privacyStatus"]:
        log.warning("youtube applied privacy %s instead of %s for video %s (unaudited project?)",
                    applied, metadata["status"]["privacyStatus"], video_id)
    return result


def _set_thumbnail(target: dict, video_id: str, token: str) -> None:
    """Upload a custom thumbnail if the item names one. Never fails the publication."""
    asset_id = (target.get("options") or {}).get("thumbnail_asset_id")
    if not asset_id:
        return
    from ..db import one
    asset = one("SELECT * FROM media_assets WHERE id = %s AND org_id = %s",
                (int(asset_id), target["org_id"]))
    if not asset:
        return
    try:
        payload, _name, mime = connectors._fetch_bytes(asset, max_bytes=2 * 1024 * 1024,
                                                       platform="YouTube thumbnail")
        rest.call(f"{UPLOAD}/thumbnails/set?videoId={video_id}", method="POST", data=payload,
                  content_type=mime, headers={"Authorization": f"Bearer {token}"},
                  label="YouTube")
    except connectors.ConnectorError as exc:
        # Custom thumbnails need a verified channel; the video is live regardless.
        log.info("youtube thumbnail not set for %s: %s", video_id, exc)


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    posts = posts_of(target["id"])
    video_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not video_id:
        return Metrics(False, "No YouTube video id is recorded for this destination.")
    dest = dest if dest is not None else destination_of(target)
    try:
        token = access_token(dest)
        reply = rest.call(f"{API}/videos?part=statistics&id={video_id}",
                          headers={"Authorization": f"Bearer {token}"}, label="YouTube").body
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))
    items = reply.get("items") or []
    if not items:
        return Metrics(False, "YouTube returned no statistics -- the video may be private, "
                              "processing or deleted.")
    stats = items[0].get("statistics") or {}
    return Metrics(True, values={k: int(v) for k, v in
                                 (("views", stats.get("viewCount")),
                                  ("likes", stats.get("likeCount")),
                                  ("comments", stats.get("commentCount"))) if v is not None})


PROVIDER = Provider(key="youtube", label="YouTube", publish=publish, verify=verify,
                    readiness=readiness, metrics=metrics, modes=("api",), many_destinations=True)
