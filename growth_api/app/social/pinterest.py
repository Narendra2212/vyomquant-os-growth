"""Pinterest publishing through Pinterest's own API v5 -- image and video pins to a board.

PROVENANCE. Written against Pinterest's API v5 documentation (OAuth, `GET /v5/boards`,
`POST /v5/pins`, `POST /v5/media`, `GET /v5/media/{id}`). Not adapted from any client.

WHAT YOU NEED, ONCE. A Pinterest developer app (developers.pinterest.com) with the redirect URI
shown on the setup page, then "Connect account". A new app starts on Trial access; Pinterest
grants Standard access on request. Set PINTEREST_API_BASE to https://api-sandbox.pinterest.com
to post to the sandbox while on Trial.

A DESTINATION IS A BOARD. Type the board's name or id; `verify` resolves a name to the id and
records it, so nobody has to dig an id out of a URL.

Images are sent as base64, so no public URL is needed. Videos use Pinterest's two-step media
upload: register, upload to the URL Pinterest gives, wait for `succeeded`, then create the pin.
"""
from __future__ import annotations

import base64
import logging
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .. import connectors, crypto, storage
from ..db import one
from . import (Metrics, Provider, Readiness, Verdict, assets_of, destination_of,
               pre_publish_block, record_post, rest, utm_url)

log = logging.getLogger(__name__)

TITLE_LIMIT = 100
DESCRIPTION_LIMIT = 500
IMAGE_MAX_BYTES = 20 * 1024 * 1024


def enabled() -> bool:
    return connectors._flag("PINTEREST_ENABLED", False)


def api() -> str:
    return (connectors._env("PINTEREST_API_BASE") or "https://api.pinterest.com").rstrip("/")


def _token(dest: dict | None, org_id: int | None) -> str:
    from . import oauth
    account = None
    if dest and dest.get("social_account_id"):
        account = one("""SELECT * FROM social_accounts WHERE id = %s AND platform = 'pinterest'
                           AND token_ciphertext IS NOT NULL""", (dest["social_account_id"],))
    if account is None and org_id:
        account = one("""SELECT * FROM social_accounts
                           WHERE org_id = %s AND platform = 'pinterest' AND status = 'connected'
                             AND token_ciphertext IS NOT NULL
                        ORDER BY updated_at DESC LIMIT 1""", (org_id,))
    if account is None:
        raise connectors.ConnectorError(
            "No Pinterest account is connected. Press 'Connect account' on Setup → Pinterest.")
    try:
        return oauth.access_token(account)
    except oauth.OAuthError as exc:
        raise connectors.ConnectorError(str(exc)) from None


def _call(path: str, token: str, **kwargs) -> dict:
    return rest.call(f"{api()}/v5{path}", headers={"Authorization": f"Bearer {token}"},
                     label="Pinterest", **kwargs).body


def readiness() -> Readiness:
    if not enabled():
        return Readiness(ok=False, mode="", detail=(
            "Publishing to Pinterest is switched off. Set PINTEREST_ENABLED=true once the app's "
            "client id and secret are saved and the account is connected."))
    if not crypto.available():
        return Readiness(ok=False, mode="", detail=(
            "Pinterest tokens are stored encrypted and no encryption key is configured. "
            + crypto.unavailable_reason()))
    if not (connectors._env("PINTEREST_CLIENT_ID") and connectors._env("PINTEREST_CLIENT_SECRET")):
        return Readiness(ok=False, mode="",
                         detail="Set PINTEREST_CLIENT_ID and PINTEREST_CLIENT_SECRET.")
    return Readiness(ok=True, mode="api", detail="Pinterest pins are ready (image and video).")


def _board_id(dest: dict) -> str:
    return str((dest.get("metadata") or {}).get("board_id") or dest["external_destination_id"])


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled", detail="Pinterest publishing is switched off.")
    try:
        token = _token(dest, dest.get("org_id"))
        boards = _call("/boards?page_size=100", token).get("items") or []
    except Exception as exc:  # noqa: BLE001
        return Verdict(status="needs_permission", detail=str(exc)[:500])
    wanted = str(dest["external_destination_id"]).strip()
    match = next((b for b in boards if str(b.get("id")) == wanted), None) or next(
        (b for b in boards if str(b.get("name") or "").strip().lower() == wanted.lower()), None)
    if match is None:
        names = ", ".join(str(b.get("name")) for b in boards[:10]) or "none"
        return Verdict(status="needs_permission", detail=(
            f"No board named or numbered '{wanted}' on this account. Boards: {names}."))
    return Verdict(status="active", detail=f"Pins go to the board '{match.get('name')}'.",
                   permissions=("pins:write",),
                   metadata={"board_id": str(match.get("id")), "board_name": match.get("name")})


def _image_source(asset: dict) -> dict:
    payload, _name, mime = connectors._fetch_bytes(asset, max_bytes=IMAGE_MAX_BYTES,
                                                   platform="Pinterest")
    return {"source_type": "image_base64", "content_type": mime or "image/jpeg",
            "data": base64.b64encode(payload).decode()}


def _upload_video(token: str, asset: dict, seconds: int = 300) -> str:
    reg = _call("/media", token, method="POST", json_body={"media_type": "video"})
    media_id, upload_url = reg.get("media_id"), reg.get("upload_url")
    params = reg.get("upload_parameters") or {}
    if not media_id or not upload_url:
        raise connectors.ConnectorError("Pinterest returned no media upload slot.")
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(storage.fetch_to(asset["storage_key"], Path(tmp) / asset["filename"]))
        boundary = "----vq" + uuid.uuid4().hex
        parts = b"".join(
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n"
             ).encode() for k, v in params.items())
        body = (parts + f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"video.mp4\"\r\nContent-Type: video/mp4\r\n\r\n".encode()
                + local.read_bytes() + f"\r\n--{boundary}--\r\n".encode())
    request = urllib.request.Request(upload_url, data=body, method="POST")
    request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        raise connectors.ConnectorError(f"Pinterest's upload host refused the video "
                                        f"(HTTP {exc.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise connectors.ConnectorError(
            f"Pinterest's upload host could not be reached ({type(exc).__name__}).") from None
    deadline = time.monotonic() + seconds
    while True:
        state = str(_call(f"/media/{media_id}", token).get("status") or "")
        if state == "succeeded":
            return str(media_id)
        if state == "failed":
            raise connectors.ConnectorError("Pinterest could not process the video.")
        if time.monotonic() >= deadline:
            raise connectors.ConnectorError("Pinterest is still processing the video; the "
                                            "publish is retried, nothing was pinned yet.")
        time.sleep(5)


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": "Publishing to Pinterest is switched off (PINTEREST_ENABLED)."}
    dest = dest if dest is not None else destination_of(target)
    if dest is None:
        return {"error": "A Pinterest pin needs a board. Add the board as a destination."}
    blocked = pre_publish_block(target, dest)
    if blocked:
        return {"error": blocked, "blocked": True}
    assets = assets_of(target["item_id"]) if target.get("item_id") else []
    if not assets:
        return {"error": "Every pin needs an image or a video; this item has no media."}
    try:
        token = _token(dest, target.get("org_id"))
        text = connectors._text_of(target, "pinterest")
        item = one("SELECT title FROM social_content_items WHERE id = %s", (target["item_id"],))
        title = (target.get("title") or (item or {}).get("title") or text[:90]).strip()
        asset = assets[0]
        if str(asset.get("kind") or "").lower() == "video":
            source = {"source_type": "video_id", "media_id": _upload_video(token, asset),
                      "cover_image_key_frame_time": 1}
        else:
            source = _image_source(asset)
        body = {"board_id": _board_id(dest), "title": title[:TITLE_LIMIT],
                "description": text[:DESCRIPTION_LIMIT], "media_source": source}
        link = (target.get("options") or {}).get("link") or connectors._env("PINTEREST_LINK")
        if link:
            body["link"] = utm_url(link, target, dest)
        pin = _call("/pins", token, method="POST", json_body=body)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}
    pin_id = str(pin.get("id") or "")
    if not pin_id:
        return {"error": "Pinterest accepted the request but returned no pin id."}
    url = f"https://www.pinterest.com/pin/{pin_id}/"
    record_post(target, sequence=0, provider_post_id=pin_id, published_url=url)
    from . import mark_posted
    mark_posted(dest.get("id"))
    return {"external_post_id": pin_id, "external_url": url, "draft_kind": "internal"}


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    pin_id = target.get("external_post_id")
    if not pin_id:
        return Metrics(False, "No pin id is recorded for this destination.")
    dest = dest if dest is not None else destination_of(target)
    try:
        token = _token(dest, target.get("org_id"))
        data = _call(f"/pins/{pin_id}?pin_metrics=true", token)
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))
    lifetime = ((data.get("pin_metrics") or {}).get("lifetime_metrics") or {})
    if not lifetime:
        return Metrics(False, "Pinterest returned no metrics for this pin yet.")
    return Metrics(True, values={k: int(v) for k, v in lifetime.items()
                                 if isinstance(v, (int, float))})


PROVIDER = Provider(key="pinterest", label="Pinterest", publish=publish, verify=verify,
                    readiness=readiness, metrics=metrics, modes=("api",),
                    many_destinations=True)
