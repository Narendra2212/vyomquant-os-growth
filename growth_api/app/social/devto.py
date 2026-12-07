"""Dev.to (Forem) article publishing.

PROVENANCE. Written against the Forem API documentation (https://developers.forem.com/api/v1)
-- not adapted from any existing client.

Dev.to is a long-form destination, so the shapes differ from the short-post providers:

* the **title** is a first-class field and is required -- `target.title` is used, and a target
  with an empty one is refused rather than published as "Untitled";
* the body is **Markdown**, published as written;
* `tags` (max four), `canonical_url` and `series` come from the target's `options`, so an article
  republished from the company blog points search engines at the original;
* `options.draft = true` creates an unpublished Dev.to draft, which is how a team stages the
  article on the platform for a last visual check after approving it here.

The credential is a per-user API key sent in the `api-key` header. There is no OAuth step and no
expiry, which makes this the simplest provider to run -- and the reason its key must be a
dedicated one that can be revoked, not a personal key reused elsewhere.

Dev.to returns the new article's `id` and public `url` in the body, so both are read directly;
nothing about the URL is constructed.
"""
from __future__ import annotations

import logging

from .. import connectors, crypto
from . import (Metrics, Provider, Readiness, Verdict, destination_of, destination_secret,
               posts_of, pre_publish_block, record_post, rest)

log = logging.getLogger(__name__)

API = "https://dev.to/api"
MAX_TAGS = 4
#: Forem has no documented body ceiling; this keeps a runaway generation from being posted.
BODY_LIMIT = 100_000


def enabled() -> bool:
    return connectors._flag("DEVTO_ENABLED", False)


def _key(dest: dict | None) -> str:
    if dest and dest.get("secret_ciphertext"):
        try:
            return destination_secret(dest)
        except crypto.CryptoUnavailable as exc:
            raise connectors.ConnectorError(
                f"This destination has its own Dev.to API key and it could not be read: "
                f"{exc}") from None
    key = connectors._env("DEVTO_API_KEY")
    if not key:
        raise connectors.ConnectorError(
            "No Dev.to API key is available. Create one at dev.to/settings/extensions and store "
            "it against this destination, or set DEVTO_API_KEY.")
    return key


def readiness() -> Readiness:
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Dev.to is switched off. Set DEVTO_ENABLED=true once an API "
                    "key is configured. Approved content waits; nothing is lost."))
    if not crypto.available():
        return Readiness(ok=False, mode="",
                         detail=("Dev.to API keys are stored encrypted and no encryption key is "
                                 "configured. " + crypto.unavailable_reason()))
    return Readiness(ok=True, mode="api",
                     detail=("Dev.to publishing is ready. Articles are Markdown with a required "
                             "title; tags, canonical_url and draft come from the target options."))


def mode() -> str:
    return "api" if enabled() else "disabled"


def verify(dest: dict) -> Verdict:
    if not enabled():
        return Verdict(status="disabled", detail="Dev.to publishing is switched off "
                                                   "(DEVTO_ENABLED).")
    try:
        key = _key(dest)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    try:
        me = rest.call(f"{API}/users/me", headers={"api-key": key}, label="Dev.to").body
    except rest.meta.TokenExpired:
        return Verdict(status="revoked",
                       detail="Dev.to rejected the API key. Create a new one at "
                              "dev.to/settings/extensions and store it again.")
    except rest.meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))
    username = str(me.get("username") or "")
    named = str(dest.get("external_destination_id") or "").strip().lstrip("@")
    if named and username and named.lower() != username.lower():
        return Verdict(status="needs_permission",
                       detail=(f"This key belongs to @{username}, not @{named}. Store the key "
                               f"for the account this destination names."))
    return Verdict(status="active", detail=f"The key resolves to @{username}.",
                   permissions=("articles:write",), metadata={"username": username})


def _tags(options: dict) -> list[str]:
    raw = options.get("tags") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    out = []
    for tag in raw:
        clean = "".join(ch for ch in str(tag).lower() if ch.isalnum())
        if clean and clean not in out:
            out.append(clean[:30])
    return out[:MAX_TAGS]


def publish(target: dict, dest: dict | None = None) -> dict:
    if not enabled():
        return {"error": ("Publishing to Dev.to is switched off. Set DEVTO_ENABLED=true. The "
                          "approval stands and this destination publishes once it is on.")}
    dest = dest if dest is not None else destination_of(target)
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}
    try:
        key = _key(dest)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}
    title = (target.get("title") or "").strip()
    body = (target.get("body") or "").strip()
    if not title or title.lower() == "untitled":
        return {"error": "A Dev.to article needs a real title. Edit this destination's title "
                         "and approve it again."}
    if not body:
        return {"error": "There is nothing to send: the article body is empty."}
    if len(body) > BODY_LIMIT:
        return {"error": f"The article is {len(body)} characters, over the {BODY_LIMIT} this "
                         f"provider will send."}
    options = target.get("options") or {}
    article: dict = {"title": title[:128], "body_markdown": body,
                     "published": not bool(options.get("draft"))}
    tags = _tags(options)
    if tags:
        article["tags"] = tags
    if options.get("canonical_url"):
        article["canonical_url"] = str(options["canonical_url"])
    if options.get("series"):
        article["series"] = str(options["series"])[:100]

    created = rest.call(f"{API}/articles", method="POST", headers={"api-key": key},
                        json_body={"article": article}, label="Dev.to").body
    post_id = str(created.get("id") or "")
    if not post_id:
        return {"error": ("Dev.to accepted the request but returned no article id, so this "
                          "publication cannot be confirmed.")}
    url = str(created.get("url") or "")
    record_post(target, sequence=0, provider_post_id=post_id, published_url=url,
                response_metadata={"published": article["published"]})
    return {"external_post_id": post_id, "external_url": url,
            "draft_kind": "native" if not article["published"] else "internal"}


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    posts = posts_of(target["id"])
    post_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not post_id:
        return Metrics(False, "No Dev.to article id is recorded for this destination.")
    try:
        reply = rest.call(f"{API}/articles/{post_id}", label="Dev.to").body
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))
    if "public_reactions_count" not in reply:
        return Metrics(False, "Dev.to returned no counts for this article.")
    values = {"reactions": int(reply.get("public_reactions_count") or 0),
              "comments": int(reply.get("comments_count") or 0)}
    if reply.get("page_views_count") is not None:
        values["views"] = int(reply["page_views_count"])
    return Metrics(True, values=values)


PROVIDER = Provider(key="devto", label="Dev.to", publish=publish, verify=verify,
                    readiness=readiness, metrics=metrics, modes=("api",), many_destinations=False)
