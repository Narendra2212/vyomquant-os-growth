"""Bluesky publishing over the AT Protocol, with an app password.

PROVENANCE. Written against the AT Protocol's own documentation -- https://docs.bsky.app/docs/api
and the `com.atproto.server.createSession`, `com.atproto.repo.createRecord` and
`com.atproto.repo.uploadBlob` lexicons -- not adapted from any existing client.

WHY AN APP PASSWORD AND NOT OAUTH.

Bluesky's OAuth profile requires DPoP-bound tokens, a client-metadata document served from a
public URL and per-request proof signing. That is a real amount of machinery for a deployment that
posts as *itself*. An app password is Bluesky's documented credential for exactly that case, is
revocable on its own without touching the account password, and is stored here encrypted like
every other credential. It is never the account password: a destination whose secret looks like
one (contains no dashes in the 4x4 app-password shape) is not rejected, because the shape is not
a guarantee, but the setup text says so.

WHAT A POST IS.

One `app.bsky.feed.post` record created in the author's repository. The reply carries an
`at://did/app.bsky.feed.post/rkey` URI and a CID; the public link is built from the DID and the
record key, both of which are in that URI, so nothing about the URL is guessed.

TWO THINGS THAT PRODUCE A WRONG POST RATHER THAN AN ERROR.

**Links are not links unless they have facets.** Bluesky does not parse text. A URL in the body
is plain characters until a `facet` marks its byte range, and the range is in *UTF-8 bytes*, not
characters. A body with an emoji before the link would otherwise highlight the wrong span.
`_facets` computes byte offsets from the encoded text.

**The limit is 300 graphemes.** `len()` counts code points, which is never fewer than graphemes,
so a post that passes here passes there. The bias is toward refusing a post that would have
fitted (a long emoji sequence), which is the safe direction.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from .. import connectors, crypto
from . import (Metrics, Provider, Readiness, Verdict, destination_of, destination_secret,
               posts_of, pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

TEXT_LIMIT = 300
#: Bluesky's documented blob ceiling for an image.
IMAGE_MAX_BYTES = 1_000_000
DEFAULT_PDS = "https://bsky.social"

_URL = re.compile(r"https?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]}]", re.IGNORECASE)
_TAG = re.compile(r"(?<![\w&])#([^\d\s\W][\w]{0,63})", re.UNICODE)


def enabled() -> bool:
    return connectors._flag("BLUESKY_ENABLED", False)


def pds() -> str:
    return (connectors._env("BLUESKY_PDS") or DEFAULT_PDS).rstrip("/")


def _xrpc(method: str) -> str:
    return f"{pds()}/xrpc/{method}"


def _identifier(dest: dict | None) -> str:
    if dest and (dest.get("external_destination_id") or "").strip():
        return str(dest["external_destination_id"]).strip().lstrip("@")
    return connectors._env("BLUESKY_HANDLE").lstrip("@")


def _password(dest: dict | None) -> str:
    """The app password: the destination's own secret, else the deployment fallback.

    A decryption failure raises rather than falling through -- publishing from whichever identity
    still happened to work is worse than not publishing.
    """
    if dest and dest.get("secret_ciphertext"):
        try:
            return destination_secret(dest)
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own Bluesky app password and it could not be read: "
                f"{exc}") from None
    value = connectors._env("BLUESKY_APP_PASSWORD")
    if not value:
        raise connectors.ConnectorError(
            "No Bluesky app password is available. Store one against this destination, or set "
            "BLUESKY_APP_PASSWORD as a deployment-wide fallback. Create it at "
            "bsky.app/settings/app-passwords -- never use the account password.")
    return value


def readiness() -> Readiness:
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Bluesky is switched off. Set BLUESKY_ENABLED=true once an app "
                    "password is configured. Approved content waits; nothing is lost."))
    if not crypto.available():
        return Readiness(ok=False, mode="",
                         detail=("Bluesky app passwords are stored encrypted and no encryption "
                                 "key is configured. " + crypto.unavailable_reason()))
    return Readiness(
        ok=True, mode="api",
        detail=(f"Bluesky publishing is ready against {pds()}. Posts up to {TEXT_LIMIT} "
                f"characters, links are made clickable, one image up to 1 MB per post."))


def mode() -> str:
    return "api" if enabled() else "disabled"


def _session(identifier: str, password: str) -> dict:
    """Log in. Returns {accessJwt, did, handle}. Raises with a sentence on refusal."""
    reply = rest.call(_xrpc("com.atproto.server.createSession"), method="POST",
                      json_body={"identifier": identifier, "password": password},
                      label="Bluesky")
    jwt, did = reply.body.get("accessJwt"), reply.body.get("did")
    if not jwt or not did:
        raise connectors.ConnectorError(
            "Bluesky accepted the login but returned no session, so nothing can be published.")
    return {"jwt": jwt, "did": did, "handle": reply.body.get("handle") or identifier}


def _facets(text: str) -> list[dict]:
    """Link and hashtag facets, with UTF-8 *byte* offsets as the lexicon requires."""
    out: list[dict] = []
    encoded = text.encode("utf-8")

    def span(start: int, end: int) -> dict:
        return {"byteStart": len(text[:start].encode("utf-8")),
                "byteEnd": len(text[:end].encode("utf-8"))}

    for m in _URL.finditer(text):
        out.append({"index": span(m.start(), m.end()),
                    "features": [{"$type": "app.bsky.richtext.facet#link", "uri": m.group(0)}]})
    for m in _TAG.finditer(text):
        out.append({"index": span(m.start(), m.end()),
                    "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": m.group(1)}]})
    assert all(f["index"]["byteEnd"] <= len(encoded) for f in out)
    return out


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled", detail="Bluesky publishing is switched off "
                                                   "(BLUESKY_ENABLED).")
    identifier = _identifier(dest)
    if not identifier:
        return Verdict(status="needs_permission",
                       detail="This destination names no Bluesky handle. Add it as the "
                              "destination identifier, for example vyomquant.bsky.social.")
    try:
        session = _session(identifier, _password(dest))
    except rest.meta.TokenExpired:
        return Verdict(status="revoked",
                       detail=("Bluesky refused the login. The app password is wrong or has "
                               "been revoked -- create a new one at bsky.app/settings/"
                               "app-passwords and store it again."))
    except rest.meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    return Verdict(status="active",
                   detail=f"Logged in as @{session['handle']} ({session['did']}).",
                   permissions=("com.atproto.repo.createRecord",),
                   metadata={"did": session["did"], "handle": session["handle"]})


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": ("Publishing to Bluesky is switched off. Set BLUESKY_ENABLED=true. The "
                          "approval stands and this destination publishes once it is on.")}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}
    identifier = _identifier(dest)
    if not identifier:
        return {"error": "This Bluesky target names no handle, so there is nowhere to send it."}

    try:
        text = connectors._text_of(target, "bluesky")
        password = _password(dest)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}
    if len(text) > TEXT_LIMIT:
        return {"error": (f"The text is {len(text)} characters and Bluesky accepts "
                          f"{TEXT_LIMIT}. Edit this destination's text and approve it again.")}
    asset = connectors._asset_of(target)
    if not text and asset is None:
        return {"error": "There is nothing to send: no text and no media."}
    if asset is not None and str(asset.get("kind") or "").lower() not in ("image", "photo"):
        return {"error": ("Bluesky takes an image here; this target carries "
                          f"{asset.get('kind') or 'unknown'} media. Publish the text without "
                          f"media, or attach an image.")}
    try:
        blob_bytes = (connectors._fetch_bytes(asset, max_bytes=IMAGE_MAX_BYTES,
                                              platform="Bluesky") if asset else None)
    except connectors.ConnectorError as exc:
        # Shaping failure: permanent, so returned (the job does not retry) rather than raised.
        return {"error": str(exc)}

    session = _session(identifier, password)
    auth = {"Authorization": f"Bearer {session['jwt']}"}

    record: dict = {"$type": "app.bsky.feed.post", "text": text,
                    "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "langs": ["en"]}
    facets = _facets(text)
    if facets:
        record["facets"] = facets
    if blob_bytes is not None:
        payload, _name, mime = blob_bytes
        uploaded = rest.call(_xrpc("com.atproto.repo.uploadBlob"), method="POST", headers=auth,
                             data=payload, content_type=mime, label="Bluesky")
        blob = uploaded.body.get("blob")
        if not blob:
            return {"error": ("Bluesky accepted the image upload but returned no blob, so the "
                              "post was not sent -- the reviewer approved a post with its image.")}
        alt = str((target.get("options") or {}).get("alt") or target.get("title") or "")[:1000]
        record["embed"] = {"$type": "app.bsky.embed.images",
                           "images": [{"alt": alt, "image": blob}]}

    created = rest.call(_xrpc("com.atproto.repo.createRecord"), method="POST", headers=auth,
                        json_body={"repo": session["did"], "collection": "app.bsky.feed.post",
                                   "record": record}, label="Bluesky")
    uri = str(created.body.get("uri") or "")
    if not uri:
        return {"error": ("Bluesky accepted the request but returned no record URI, so this "
                          "publication cannot be confirmed.")}
    rkey = uri.rsplit("/", 1)[-1]
    url = f"https://bsky.app/profile/{session['handle']}/post/{rkey}"
    record_post(target, sequence=0, provider_post_id=uri, published_url=url,
                response_metadata={"did": session["did"], "cid": created.body.get("cid", "")})
    return {"external_post_id": uri, "external_url": url, "draft_kind": "internal"}


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    posts = posts_of(target["id"])
    uri = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not uri:
        return Metrics(False, "No Bluesky post URI is recorded for this destination.")
    try:
        # Public AppView endpoint: reading a post's counts needs no login.
        reply = rest.call("https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts?uris="
                          + rest_quote(uri), label="Bluesky")
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))
    items = reply.body.get("posts") or []
    if not items:
        return Metrics(False, "Bluesky returned no post for this URI -- it may have been deleted.")
    post = items[0]
    return Metrics(True, values={"likes": int(post.get("likeCount") or 0),
                                 "reposts": int(post.get("repostCount") or 0),
                                 "replies": int(post.get("replyCount") or 0),
                                 "quotes": int(post.get("quoteCount") or 0)})


def rest_quote(value: str) -> str:
    import urllib.parse
    return urllib.parse.quote(value, safe="")


PROVIDER = Provider(key="bluesky", label="Bluesky", publish=publish, verify=verify,
                    readiness=readiness, metrics=metrics, modes=("api",),
                    many_destinations=False)
