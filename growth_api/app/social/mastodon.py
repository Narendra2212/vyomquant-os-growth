"""Mastodon (and any Mastodon-API-compatible server) publishing.

PROVENANCE. Written against the Mastodon API documentation -- https://docs.joinmastodon.org/methods/statuses/
and https://docs.joinmastodon.org/methods/media/ -- not adapted from any existing client.

THE INSTANCE IS THE DESTINATION.

Mastodon is federated: there is no single host. The destination identifier is therefore the
instance (`mastodon.social`, `https://fosstodon.org`), and the access token belongs to an
application registered on *that* instance. `MASTODON_INSTANCE` is the deployment-wide fallback.
A bare hostname is normalised to `https://` and an `http://` scheme is refused, because a bearer
token over cleartext is a token handed to the network.

IDEMPOTENCY IS NATIVE, SO IT IS USED.

`POST /api/v1/statuses` honours an `Idempotency-Key` header: a second request with the same key
within the server's window returns the first status instead of creating another. The key here is
derived from the target id, so a retry after a lost response -- the classic duplicate-post bug --
cannot double post even if the job queue's own guard were bypassed.

MEDIA IS TWO STEPS.

`POST /api/v2/media` uploads the file and answers 200 (ready) or 202 (still processing); a 202
status cannot be attached until it is ready, so `_wait_for_media` polls `GET /api/v1/media/:id`
for the documented 200. Up to four attachments are allowed; this sends the item's leading asset,
the same one every other provider here reads through `connectors._asset_of`.

THE CHARACTER LIMIT IS PER INSTANCE.

500 is the default, not a rule: instances raise it, and the real value is in
`/api/v2/instance` at `configuration.statuses.max_characters`. `verify` records it in the
destination's metadata, and `publish` reads it from there when present, falling back to 500. A
URL counts as 23 characters regardless of length on the default server, so this is a conservative
bound -- a post that passes here passes there.
"""
from __future__ import annotations

import logging
import time
import urllib.parse

from .. import connectors, crypto
from . import (Metrics, Provider, Readiness, Verdict, destination_of, destination_secret,
               posts_of, pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

DEFAULT_LIMIT = 500
MEDIA_POLL_SECONDS = 2.0
MEDIA_POLL_ATTEMPTS = 15
MEDIA_MAX_BYTES = 16 * 1024 * 1024


def enabled() -> bool:
    return connectors._flag("MASTODON_ENABLED", False)


def base_url(dest: dict | None) -> str:
    """The instance origin, `https://` only. Raises ConnectorError on a refusal-worthy value."""
    raw = ""
    if dest and (dest.get("external_destination_id") or "").strip():
        raw = str(dest["external_destination_id"]).strip()
    raw = raw or connectors._env("MASTODON_INSTANCE")
    if not raw:
        raise connectors.ConnectorError(
            "No Mastodon instance is set. Name it as the destination identifier (for example "
            "mastodon.social) or set MASTODON_INSTANCE.")
    if raw.lower().startswith("http://"):
        raise connectors.ConnectorError(
            "A Mastodon instance must be reached over https. A bearer token over http would be "
            "sent in the clear.")
    if not raw.lower().startswith("https://"):
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    if not parsed.hostname:
        raise connectors.ConnectorError(f"'{raw}' is not a usable Mastodon instance address.")
    return f"https://{parsed.netloc}"


def _token(dest: dict | None) -> str:
    if dest and dest.get("secret_ciphertext"):
        try:
            return destination_secret(dest)
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own Mastodon token and it could not be read: "
                f"{exc}") from None
    token = connectors._env("MASTODON_ACCESS_TOKEN")
    if not token:
        raise connectors.ConnectorError(
            "No Mastodon access token is available. Store one against this destination, or set "
            "MASTODON_ACCESS_TOKEN. Create it under Preferences > Development with the "
            "write:statuses and write:media scopes.")
    return token


def readiness() -> Readiness:
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Mastodon is switched off. Set MASTODON_ENABLED=true once an "
                    "access token is configured. Approved content waits; nothing is lost."))
    if not crypto.available():
        return Readiness(ok=False, mode="",
                         detail=("Mastodon tokens are stored encrypted and no encryption key is "
                                 "configured. " + crypto.unavailable_reason()))
    return Readiness(
        ok=True, mode="api",
        detail=("Mastodon publishing is ready. Posts are idempotent per target, so a retry "
                "cannot double-post. Needs write:statuses (and write:media for images)."))


def mode() -> str:
    return "api" if enabled() else "disabled"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _limit(dest: dict | None) -> int:
    try:
        value = int(((dest or {}).get("metadata") or {}).get("max_characters") or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else DEFAULT_LIMIT


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled",
                       detail="Mastodon publishing is switched off (MASTODON_ENABLED).")
    try:
        base, token = base_url(dest), _token(dest)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    try:
        me = rest.call(f"{base}/api/v1/accounts/verify_credentials", headers=_auth(token),
                       label="Mastodon").body
    except rest.meta.TokenExpired:
        return Verdict(status="revoked",
                       detail="Mastodon rejected the token. It was revoked or belongs to a "
                              "different instance -- create a new one on this instance.")
    except rest.meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    limit = DEFAULT_LIMIT
    try:
        info = rest.call(f"{base}/api/v2/instance", label="Mastodon").body
        limit = int(((info.get("configuration") or {}).get("statuses") or {})
                    .get("max_characters") or DEFAULT_LIMIT)
    except (connectors.ConnectorError, TypeError, ValueError):
        pass  # The default is a safe bound; failing verification over it would be wrong.
    return Verdict(status="active",
                   detail=f"The token resolves to @{me.get('acct') or me.get('username')} on "
                          f"{base}. Character limit: {limit}.",
                   permissions=("write:statuses",),
                   metadata={"acct": me.get("acct", ""), "account_id": str(me.get("id", "")),
                             "max_characters": limit})


def _wait_for_media(base: str, token: str, media_id: str) -> None:
    for _ in range(MEDIA_POLL_ATTEMPTS):
        reply = rest.call(f"{base}/api/v1/media/{media_id}", headers=_auth(token),
                          label="Mastodon")
        if reply.status == 200:
            return
        time.sleep(MEDIA_POLL_SECONDS)
    raise connectors.ConnectorError(
        "Mastodon is still processing the attachment. The post was not sent; it retries.")


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": ("Publishing to Mastodon is switched off. Set MASTODON_ENABLED=true. "
                          "The approval stands and this destination publishes once it is on.")}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}
    try:
        base, token = base_url(dest), _token(dest)
        text = connectors._text_of(target, "mastodon")
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}
    limit = _limit(dest)
    if len(text) > limit:
        return {"error": (f"The text is {len(text)} characters and this Mastodon instance "
                          f"accepts {limit}. Edit this destination's text and approve it again.")}
    asset = connectors._asset_of(target)
    if not text and asset is None:
        return {"error": "There is nothing to send: no text and no media."}
    if asset is not None and str(asset.get("kind") or "").lower() not in ("image", "photo",
                                                                          "video"):
        return {"error": (f"Mastodon takes an image or a video here; this target carries "
                          f"{asset.get('kind') or 'unknown'} media.")}
    try:
        blob = (connectors._fetch_bytes(asset, max_bytes=MEDIA_MAX_BYTES, platform="Mastodon")
                if asset else None)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    auth = _auth(token)
    form: dict = {"status": text, "visibility": "public"}
    if (target.get("options") or {}).get("sensitive"):
        form["sensitive"] = "true"
    if blob is not None:
        payload, name, mime = blob
        body, content_type = connectors._multipart(
            {"description": str((target.get("options") or {}).get("alt")
                                or target.get("title") or "")[:1500]},
            {"file": (name, payload, mime)})
        up = rest.call(f"{base}/api/v2/media", method="POST", headers=auth, data=body,
                       content_type=content_type, label="Mastodon")
        media_id = str(up.body.get("id") or "")
        if not media_id:
            return {"error": ("Mastodon accepted the upload but returned no media id, so the "
                              "post was not sent -- the reviewer approved a post with media.")}
        if up.status == 202:
            _wait_for_media(base, token, media_id)
        form["media_ids[]"] = media_id

    created = rest.call(
        f"{base}/api/v1/statuses", method="POST",
        headers={**auth, "Idempotency-Key": f"vq-target-{target['id']}"},
        data=urllib.parse.urlencode(form).encode(),
        content_type="application/x-www-form-urlencoded", label="Mastodon").body
    post_id = str(created.get("id") or "")
    if not post_id:
        return {"error": ("Mastodon accepted the request but returned no status id, so this "
                          "publication cannot be confirmed.")}
    url = str(created.get("url") or created.get("uri") or "")
    record_post(target, sequence=0, provider_post_id=post_id, published_url=url,
                response_metadata={"instance": base})
    return {"external_post_id": post_id, "external_url": url, "draft_kind": "internal"}


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    posts = posts_of(target["id"])
    post_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not post_id:
        return Metrics(False, "No Mastodon status id is recorded for this destination.")
    dest = dest if dest is not None else destination_of(target)
    try:
        base = base_url(dest)
        reply = rest.call(f"{base}/api/v1/statuses/{post_id}", label="Mastodon").body
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))
    if "favourites_count" not in reply:
        return Metrics(False, "Mastodon returned no counts for this status.")
    return Metrics(True, values={"favourites": int(reply.get("favourites_count") or 0),
                                 "reblogs": int(reply.get("reblogs_count") or 0),
                                 "replies": int(reply.get("replies_count") or 0)})


PROVIDER = Provider(key="mastodon", label="Mastodon", publish=publish, verify=verify,
                    readiness=readiness, metrics=metrics, modes=("api",),
                    many_destinations=True)
