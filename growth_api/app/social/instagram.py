"""Instagram publishing: a media container Meta fetches, then a publish.

PROVENANCE AND LICENSING. Written against Meta's own documentation --
https://developers.facebook.com/docs/instagram-platform/content-publishing and
https://developers.facebook.com/docs/instagram/platform/instagram-api/migration-guide/ -- and not
adapted from any existing client.

THE ONE THING THAT MAKES INSTAGRAM DIFFERENT FROM EVERY OTHER PROVIDER HERE.

**There is no text-only Instagram post.** A caption is a property of a media object, so a post
without an image or a video is not a thing the API can express. Every other provider in this
package treats media as optional; this one refuses a target that has none, and says why rather
than failing at Meta with a field error.

**And media is fetched, not uploaded.** Meta's documentation states that media used in a
publishing attempt must be hosted somewhere publicly reachable at the time of the attempt,
because Meta pulls it. There is no byte-upload path. `meta.public_media_url` supplies that URL
through the mechanism `creative.source_url_for_asset` already built for Vizard -- an S3 presigned
GET where S3 is the backend, otherwise the HMAC-signed `/media/grant/` route -- so nothing new is
exposed and the grant expires on its own.

That second point is worth stating plainly because it inverts the usual failure mode: if this
deployment is not reachable from the internet, or the grant expires before Meta fetches it,
Instagram fails while every other platform succeeds. The error says so.

THE PROCESSING WAIT IS NOT OPTIONAL HERE.

A container holding a video is not publishable until Meta has transcoded it, and publishing too
early fails. Rather than sleeping a fixed time and hoping, this polls the container's
`status_code` until it reports `FINISHED`, which is the documented way to know. An image is
usually ready immediately but goes through the same poll, because "usually" is not a thing to
build on.

WHICH LOGIN, AND WHY THE HOST IS CONFIGURABLE.

Meta now offers two paths to the same professional accounts. Instagram API with Unified Login
authenticates against Instagram directly, needs **no linked Facebook Page**, and is served from
`graph.instagram.com`. The older path goes through Facebook Login on `graph.facebook.com`. Both
speak the same content-publishing endpoints, so this module takes the host from
`INSTAGRAM_GRAPH_HOST` rather than choosing for the deployment, and defaults to the Graph host
because that is the path a deployment with an existing Page token already has working.

App Review is needed only to publish for accounts other than your own. A tester role on your own
app covers your own account, which is the whole setup for a single-brand deployment.
"""
from __future__ import annotations

import logging
import time

from .. import connectors
from ..db import one
from . import (Metrics, Provider, Readiness, Verdict, assets_of, destination_of, meta, posts_of,
               pre_publish_block, record_post)

log = logging.getLogger(__name__)

#: Longest caption Instagram accepts.
CAPTION_LIMIT = 2200

#: Instagram's documented carousel bounds: at least two children and at most ten.
CAROUSEL_MIN = 2
CAROUSEL_MAX = 10

#: How long to keep asking whether a container is ready, and how often. A video of a few minutes
#: can take a while; giving up is better than blocking a worker forever, and the give-up message
#: names the container so an operator can check it by hand.
STATUS_POLL_ATTEMPTS = 20
STATUS_POLL_SECONDS = 5.0

#: Container states Meta reports. `FINISHED` is the only publishable one. `ERROR` and `EXPIRED`
#: are terminal, and telling them apart matters: an error is usually the media (wrong aspect
#: ratio, unreachable URL) while an expired container means the publish came too late.
READY_STATUS = "FINISHED"
TERMINAL_BAD_STATUS: frozenset[str] = frozenset({"ERROR", "EXPIRED"})

#: Fields `verify` asks for, which are NOT the same on the two login paths.
#:
#: `account_type` exists only on the Instagram-login host. Asking for it on the Graph host
#: answers "(#100) Tried accessing nonexisting field (account_type)" and fails the whole
#: request -- so `verify` reported `needs_permission` for a credential that was entirely
#: healthy, and the detail blamed the account type. Found against a live account, not inferred.
#:
#: The Graph host has no equivalent field, so on that path the account type simply is not
#: checked. That is the honest outcome rather than a gap: Meta only exposes a Page's
#: `instagram_business_account` edge for a professional account, so an id obtained that way has
#: already demonstrated what the check would have asked.
GRAPH_FIELDS = "id,username,name,media_count,followers_count"
IG_LOGIN_FIELDS = "id,username,account_type"


def _profile_fields() -> str:
    """The field list this deployment's login path actually supports."""
    return IG_LOGIN_FIELDS if "graph.instagram.com" in _host() else GRAPH_FIELDS


def enabled() -> bool:
    """Whether Instagram may be published to at all. False unless explicitly switched on."""
    return connectors._flag("INSTAGRAM_ENABLED", False)


def _host() -> str:
    """The Graph host for this deployment's Instagram login path. See the module docstring."""
    return connectors._env("INSTAGRAM_GRAPH_HOST") or meta.GRAPH_HOST


def _url(path: str) -> str:
    return meta.graph_url(path, host=_host())


def _account_for(dest: dict | None) -> dict | None:
    if not dest or not dest.get("social_account_id"):
        return None
    return one("SELECT * FROM social_accounts WHERE id = %s", (dest["social_account_id"],))


def _token(dest: dict | None) -> str:
    return meta.resolve_token(dest, _account_for(dest),
                              env_name="INSTAGRAM_ACCESS_TOKEN", label="Instagram")


def _user_id(dest: dict | None) -> str:
    """The Instagram professional account id this destination posts as.

    Not `me`, for the reason `social.threads._user_id` gives: `me` resolves to whoever the token
    belongs to, so a mis-stored token would publish to the wrong account and still report
    success.
    """
    if dest and (dest.get("external_destination_id") or "").strip():
        return str(dest["external_destination_id"]).strip()
    return connectors._env("INSTAGRAM_USER_ID")


# ---------------------------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------------------------

def readiness() -> Readiness:
    """Whether an Instagram publish would be attempted, and what stands in the way.

    The public-URL requirement is reported here rather than discovered at publish time, because
    it is a property of the deployment rather than of a post: a build with no S3 backend and no
    reachable public URL cannot publish to Instagram at all, and an operator should read that on
    the dashboard instead of from a failed job.
    """
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Instagram is switched off. Set INSTAGRAM_ENABLED=true once an "
                    "access token is configured. Approved content waits; nothing is lost by "
                    "leaving it off."))
    from .. import crypto
    if not crypto.available():
        return Readiness(
            ok=False, mode="",
            detail=("Instagram access tokens are credentials and are stored encrypted, and no "
                    "encryption key is configured. " + crypto.unavailable_reason()))

    reachable, why = _media_route_available()
    if not reachable:
        return Readiness(
            ok=False, mode="",
            detail=(f"Instagram fetches media from a URL rather than accepting an upload, and "
                    f"this deployment cannot issue one. {why}"))
    return Readiness(
        ok=True, mode="api",
        detail=(f"Instagram publishing is ready on {_host()} {meta.graph_version()}. Every post "
                f"needs an image or a video -- there is no text-only Instagram post -- and the "
                f"media is fetched by Meta over {why}"))


def _media_route_available() -> tuple[bool, str]:
    """Whether a public media URL can be issued at all, and the mechanism or the reason.

    Checked without an asset, so this answers "could this deployment ever publish to Instagram"
    rather than "can it publish this one post". S3 presigning is reported first because it is
    preferred; the signed grant route needs `GROWTH_SECRET` and a public base URL, and the
    absence of either is the real blocker worth naming.
    """
    from .. import storage
    if storage.backend() == "s3":
        ok, why = storage.s3_available()
        if ok:
            return True, "an S3 presigned GET, so the bytes never pass through this host."
        return False, f"The S3 backend is selected but unusable: {why}"
    if not connectors._env("GROWTH_SECRET"):
        return False, ("GROWTH_SECRET is not set, so no signed media link can be issued and "
                       "there is no S3 backend to presign from.")
    if not connectors._env("GROWTH_PUBLIC_URL"):
        return False, ("GROWTH_PUBLIC_URL is not set, so a signed media link would have no host "
                       "Meta could fetch it from.")
    return True, ("the signed /media/grant route on this host, which must be reachable from the "
                  "internet.")


def mode() -> str:
    return "api" if enabled() else "disabled"


# ---------------------------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------------------------

def verify(dest: dict) -> Verdict:
    """Resolve the Instagram professional account and check it is the one named."""
    if not enabled():
        return Verdict(status="disabled",
                       detail="Instagram publishing is switched off (INSTAGRAM_ENABLED).")

    user_id = _user_id(dest)
    if not user_id:
        return Verdict(
            status="needs_permission",
            detail=("This destination names no Instagram account id. Add the professional "
                    "account's numeric id as the destination identifier."))
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    try:
        profile = meta.request(_url(user_id),
                               params={"fields": _profile_fields()}, token=token)
    except meta.TokenExpired as exc:
        return Verdict(status="revoked", detail=str(exc))
    except meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(
            status="needs_permission",
            detail=(f"{exc} Instagram publishing needs a professional (Business or Creator) "
                    f"account. For your own account, a tester role on the app is enough -- App "
                    f"Review is only needed to publish for other people's accounts."))

    found = str(profile.get("id") or "")
    if found and found != user_id:
        return Verdict(
            status="needs_permission",
            detail=(f"This token belongs to Instagram account {found}, not {user_id}. Store the "
                    f"token for the account this destination names, or correct the id."))

    kind = str(profile.get("account_type") or "").upper()
    username = str(profile.get("username") or "")
    if kind and kind not in ("BUSINESS", "CREATOR", "MEDIA_CREATOR"):
        # Reported as a permission problem rather than accepted, because content publishing is
        # simply absent on a personal account and a first publish would fail with a field error
        # that does not mention the account type.
        return Verdict(
            status="needs_permission",
            detail=(f"@{username or user_id} is a {kind.title()} account. Content publishing "
                    f"needs a Business or Creator account -- switch it in the Instagram app "
                    f"under Account type and tools."),
            metadata={"instagram_user_id": found or user_id, "username": username,
                      "account_type": kind})
    followers = profile.get("followers_count")
    media_count = profile.get("media_count")
    return Verdict(
        status="active",
        detail=(f"The token resolves to @{username or user_id}"
                + (f" ({kind.title()})" if kind else "")
                + (f", {followers} followers, {media_count} posts"
                   if followers is not None and media_count is not None else "")
                + ". Instagram does not report publish permission on this endpoint, so a first "
                  "publish is the real proof."),
        permissions=("instagram_content_publish",),
        metadata={"instagram_user_id": found or user_id, "username": username,
                  "account_type": kind})


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def publish(target: dict, dest: dict | None = None) -> dict:
    """Publish one approved post to one Instagram professional account."""
    if not enabled():
        return {"error": ("Publishing to Instagram is switched off. Set INSTAGRAM_ENABLED=true. "
                          "The approval stands and this destination will publish once it is on.")}

    dest = dest if dest is not None else destination_of(target)
    user_id = _user_id(dest)
    if not user_id:
        return {"error": ("This Instagram target names no account, so there is nowhere to send "
                          "it. Add an Instagram account on /admin/social/destinations.")}

    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}

    asset = connectors._asset_of(target)
    if asset is None:
        # The refusal this provider exists to make clearly. Permanent: no retry will conjure an
        # image, so this returns rather than raises.
        return {"error": ("Instagram has no text-only post -- a caption belongs to an image or a "
                          "video. Attach media to this item in the media library and approve it "
                          "again, or publish this text to another platform.")}

    try:
        token = _token(dest)
        caption = connectors._text_of(target, "instagram")
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    if len(caption) > CAPTION_LIMIT:
        return {"error": (f"The caption is {len(caption)} characters and Instagram accepts "
                          f"{CAPTION_LIMIT}. Edit this destination's text and approve it again.")}

    assets = assets_of(target["item_id"]) if target.get("item_id") else []
    if len(assets) >= CAROUSEL_MIN:
        return _publish_carousel(target, dest, user_id, caption, assets, token)

    try:
        form = _container_form(caption, asset)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    container = meta.request(_url(f"{user_id}/media"), method="POST", form=form, token=token)
    creation_id = str(container.get("id") or "")
    if not creation_id:
        return {"error": ("Instagram accepted the container request but returned no container "
                          "id, so nothing can be published. Nothing was posted.")}

    ready, why = _await_container(creation_id, token)
    if not ready:
        # An unpublished container is not a post and expires on its own, so there is nothing to
        # clean up and a retry is safe -- it builds a fresh container.
        return {"error": why}

    published = meta.request(_url(f"{user_id}/media_publish"), method="POST",
                             form={"creation_id": creation_id}, token=token)
    return _confirm(target, dest, user_id, creation_id, published, token)


def _publish_carousel(target: dict, dest: dict | None, user_id: str, caption: str,
                      assets: list[dict], token: str) -> dict:
    """Publish an item with several assets as one carousel post.

    Three calls, all documented: one child container per item with `is_carousel_item=true` and
    no caption (a caption on a child is ignored at best), one parent container of type CAROUSEL
    naming the children in order, and the usual publish. Order is the album order from
    `social.assets_of`, because slide order is content.

    Every child must be FINISHED before the parent is created -- a parent built over a child that
    is still processing is rejected -- so each is polled the same way a single post is. Nothing is
    public until the last call, and an abandoned container expires on its own, so any refusal
    part-way is safe to retry from the beginning.
    """
    if len(assets) > CAROUSEL_MAX:
        return {"error": (f"This item has {len(assets)} media files and an Instagram carousel "
                          f"takes at most {CAROUSEL_MAX}. Remove some and approve it again.")}
    children: list[str] = []
    for index, asset in enumerate(assets):
        kind = str(asset.get("kind") or "").lower()
        url, _why = meta.public_media_url(asset)
        if kind in ("image", "photo"):
            form = {"image_url": url, "is_carousel_item": "true"}
        elif kind == "video":
            form = {"media_type": "VIDEO", "video_url": url, "is_carousel_item": "true"}
        else:
            return {"error": (f"Slide {index + 1} is {kind or 'unknown'} media; an Instagram "
                              f"carousel takes images and videos only.")}
        child = meta.request(_url(f"{user_id}/media"), method="POST", form=form, token=token)
        child_id = str(child.get("id") or "")
        if not child_id:
            return {"error": f"Instagram returned no container for slide {index + 1}. Nothing "
                             f"was published."}
        ready, why = _await_container(child_id, token)
        if not ready:
            return {"error": f"Slide {index + 1}: {why}"}
        children.append(child_id)

    parent = meta.request(_url(f"{user_id}/media"), method="POST", token=token,
                          form={"media_type": "CAROUSEL", "children": ",".join(children),
                                "caption": caption})
    creation_id = str(parent.get("id") or "")
    if not creation_id:
        return {"error": "Instagram returned no carousel container. Nothing was published."}
    ready, why = _await_container(creation_id, token)
    if not ready:
        return {"error": why}
    published = meta.request(_url(f"{user_id}/media_publish"), method="POST",
                             form={"creation_id": creation_id}, token=token)
    return _confirm(target, dest, user_id, creation_id, published, token)


def _container_form(caption: str, asset: dict) -> dict:
    """The container body for this media.

    `media_type` is omitted for a single image, which is Instagram's documented default, and set
    to REELS for video -- Meta retired the plain VIDEO type for feed posts, so a video published
    without it is rejected rather than appearing as a feed video.
    """
    kind = str(asset.get("kind") or "").lower()
    url, _why = meta.public_media_url(asset)
    if kind in ("image", "photo"):
        return {"image_url": url, "caption": caption}
    if kind == "video":
        return {"media_type": "REELS", "video_url": url, "caption": caption}
    raise connectors.ConnectorError(
        f"Instagram accepts an image or a video, and this target carries "
        f"{kind or 'unknown'} media.")


def _await_container(creation_id: str, token: str) -> tuple[bool, str]:
    """Poll the container until Meta says it is publishable. Returns (ready, reason).

    The documented way to know, rather than a fixed sleep. `status_code` is the field; a missing
    one is treated as not-ready rather than ready, because publishing an unready container fails
    and a false negative only costs one more poll.
    """
    for attempt in range(STATUS_POLL_ATTEMPTS):
        try:
            row = meta.request(_url(creation_id), params={"fields": "status_code,status"},
                               token=token)
        except connectors.ConnectorError as exc:
            return False, (f"The Instagram container could not be checked: {exc} Nothing was "
                           f"published.")
        status = str(row.get("status_code") or "").upper()
        if status == READY_STATUS:
            return True, "ready"
        if status in TERMINAL_BAD_STATUS:
            return False, (f"Instagram rejected the media while processing it "
                           f"({status.lower()}): {row.get('status') or 'no detail given'}. "
                           f"Nothing was published. This usually means the media could not be "
                           f"fetched from its URL, or its aspect ratio or length is outside what "
                           f"Instagram accepts.")
        if attempt < STATUS_POLL_ATTEMPTS - 1:
            time.sleep(STATUS_POLL_SECONDS)
    waited = int(STATUS_POLL_ATTEMPTS * STATUS_POLL_SECONDS)
    return False, (f"Instagram was still processing this media after {waited}s, so it was not "
                   f"published. The approval stands and a retry will build a fresh container; a "
                   f"long video may simply need longer than this deployment waits.")


def _confirm(target: dict, dest: dict | None, user_id: str, creation_id: str,
             published: dict, token: str) -> dict:
    """Turn the publish reply into the contract `publishing` expects."""
    post_id = str(published.get("id") or "")
    if not post_id:
        return {"error": ("Instagram accepted the publish request but returned no media id, so "
                          "this publication cannot be confirmed.")}
    url = ""
    try:
        detail = meta.request(_url(post_id), params={"fields": "permalink"}, token=token)
        url = str(detail.get("permalink") or "")
    except connectors.ConnectorError:
        # Confirmed published; only the link is missing. Raising here would record a successful
        # publication as a failure.
        log.info("instagram permalink lookup failed for media=%s", post_id)

    record_post(target, sequence=0, provider_post_id=post_id, published_url=url,
                response_metadata={"instagram_user_id": user_id, "creation_id": creation_id})
    return {"external_post_id": post_id, "external_url": url, "draft_kind": "internal"}


# ---------------------------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------------------------

def metrics(target: dict, dest: dict | None = None) -> Metrics:
    """Insights for one published Instagram post.

    Asked for as a metric list, like Threads. The metric names differ by media type -- a Reel
    reports `plays` where an image does not -- so an unavailable metric is skipped rather than
    reported as zero, which is what `Metrics` requires.
    """
    posts = posts_of(target["id"])
    post_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not post_id:
        return Metrics(False, "No Instagram media id is recorded for this destination.")

    dest = dest if dest is not None else destination_of(target)
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    try:
        reply = meta.request(_url(f"{post_id}/insights"),
                             params={"metric": "reach,likes,comments,saved,shares"},
                             token=token)
    except meta.TokenExpired as exc:
        return Metrics(False, str(exc))
    except meta.RateLimited as exc:
        return Metrics(False, str(exc))
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    values: dict = {}
    for row in reply.get("data") or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        series = row.get("values") or []
        if not name:
            continue
        if isinstance(series, list) and series and isinstance(series[0], dict):
            values[name] = int(series[0].get("value") or 0)
    if not values:
        return Metrics(False, "Instagram returned no insight values for this post yet.")
    return Metrics(True, values=values)


PROVIDER = Provider(
    key="instagram",
    label="Instagram",
    publish=publish,
    verify=verify,
    readiness=readiness,
    metrics=metrics,
    modes=("api",),
    many_destinations=True,
)
