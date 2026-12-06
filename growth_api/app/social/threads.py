"""Threads publishing: create a container, wait, publish it.

PROVENANCE AND LICENSING. Written against Meta's own documentation --
https://developers.facebook.com/docs/threads/posts and
https://developers.facebook.com/documentation/threads/reference/publishing -- and not adapted
from any existing client.

THREADS IS NOT FACEBOOK WITH A DIFFERENT NAME, AND THREE DIFFERENCES COST REAL TIME.

**A different host.** `graph.threads.net`, not `graph.facebook.com`. A Threads call sent to the
Graph host answers 404, which reads like a deleted object rather than a wrong base URL.

**A different version track.** `v1.0`, independent of `FB_GRAPH_VERSION`. Pointing this at a
Graph version number produces a 404 that looks like a permissions problem.

**Text must be in the body.** Container creation rejects post text passed as a query parameter.
`meta.request` keeps `params` and `form` separate precisely so this provider can put the text in
the form and nothing else has to think about it.

THE TWO CALLS, AND THE WAIT BETWEEN THEM.

    POST /{threads-user-id}/threads          -> a container id. Not a post. Nothing is public.
    POST /{threads-user-id}/threads_publish  -> the container becomes a post.

A container is a server-side draft that expires on its own. Meta's documentation advises waiting
around 30 seconds before publishing one so the upload is fully processed, and that advice is
about *media*: an image or video Meta has to fetch and transcode. For a text-only post there is
nothing to process, so the wait is applied only when there is media -- `PROCESS_WAIT_SECONDS`
rather than a flat sleep on every post, because making every text post take half a minute would
be a cost with no benefit.

WHY A FAILED PUBLISH AFTER A SUCCESSFUL CONTAINER IS NOT A DUPLICATE RISK.

A container that is never published is not a post, and it expires. So a transient failure on the
second call is safe to retry: the retry creates a fresh container and publishes that, and the
abandoned one disappears. That is the opposite of a two-phase commit where the first phase has
visible effects, and it is why this provider raises on the second call rather than trying to
recover a container id across attempts.

APP REVIEW IS NOT NEEDED TO POST AS YOURSELF.

Meta's documentation is explicit that without advanced access for
`threads_content_publish` an app may still post on behalf of Threads testers on that app. Adding
your own Threads account as a tester and accepting the invite in the Threads app is therefore the
whole setup for a single-brand deployment. Review is what lets *other people* connect their
accounts, which is a different product than this one.
"""
from __future__ import annotations

import logging
import time

from .. import connectors
from ..db import one
from . import (Metrics, Provider, Readiness, Verdict, destination_of, meta, posts_of,
               pre_publish_block, record_post)

log = logging.getLogger(__name__)

#: Longest text a Threads post accepts.
TEXT_LIMIT = 500

#: How long to wait between creating a media container and publishing it, when there is media.
#: Meta's own advice. Not applied to text-only posts, which have nothing to process.
PROCESS_WAIT_SECONDS = 30.0

#: Threads' documented ceiling on API-published posts per profile per rolling 24 hours. Recorded
#: for the readiness note rather than enforced here: the platform enforces it and returns an
#: error, and a second counter in this application would be a second thing to be wrong.
DAILY_POST_LIMIT = 250


def enabled() -> bool:
    """Whether Threads may be published to at all. False unless explicitly switched on."""
    return connectors._flag("THREADS_ENABLED", False)


def _account_for(dest: dict | None) -> dict | None:
    if not dest or not dest.get("social_account_id"):
        return None
    return one("SELECT * FROM social_accounts WHERE id = %s", (dest["social_account_id"],))


def _token(dest: dict | None) -> str:
    return meta.resolve_token(dest, _account_for(dest),
                              env_name="THREADS_ACCESS_TOKEN", label="Threads")


def _user_id(dest: dict | None) -> str:
    """The Threads user id this destination posts as.

    `me` is not used as a fallback. It resolves to whoever the token belongs to, which means a
    mis-stored token would publish to the wrong profile and the destination would still report
    success. An explicit id is what makes `verify` able to catch that mismatch.
    """
    if dest and (dest.get("external_destination_id") or "").strip():
        return str(dest["external_destination_id"]).strip()
    return connectors._env("THREADS_USER_ID")


def _wait_seconds() -> float:
    try:
        return max(0.0, float(connectors._env("THREADS_PROCESS_WAIT_SECONDS",
                                              str(PROCESS_WAIT_SECONDS))))
    except ValueError:
        return PROCESS_WAIT_SECONDS


# ---------------------------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------------------------

def readiness() -> Readiness:
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Threads is switched off. Set THREADS_ENABLED=true once an "
                    "access token is configured. Approved content waits; nothing is lost by "
                    "leaving it off."))
    from .. import crypto
    if not crypto.available():
        return Readiness(
            ok=False, mode="",
            detail=("Threads access tokens are credentials and are stored encrypted, and no "
                    "encryption key is configured. " + crypto.unavailable_reason()))
    has_env = bool(connectors._env("THREADS_ACCESS_TOKEN"))
    return Readiness(
        ok=True, mode="api",
        detail=(f"Threads publishing is ready on {meta.THREADS_HOST} "
                f"{meta.THREADS_VERSION}. Text posts publish without media. Meta allows "
                f"{DAILY_POST_LIMIT} API-published posts per profile per rolling 24 hours. "
                + ("THREADS_ACCESS_TOKEN is set as a deployment-wide fallback."
                   if has_env else
                   "No THREADS_ACCESS_TOKEN is set, so each destination must carry its own "
                   "stored token.")))


def mode() -> str:
    return "api" if enabled() else "disabled"


# ---------------------------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------------------------

def verify(dest: dict) -> Verdict:
    """Resolve the Threads profile this token belongs to and check it is the one named.

    `GET /{threads-user-id}?fields=id,username` proves the token is live and that it can see this
    profile. The id comparison is the part that matters: a token for a different profile would
    otherwise publish successfully to the wrong account, and `verify` is the only place that can
    catch it before a post exists.
    """
    if not enabled():
        return Verdict(status="disabled",
                       detail="Threads publishing is switched off (THREADS_ENABLED).")

    user_id = _user_id(dest)
    if not user_id:
        return Verdict(
            status="needs_permission",
            detail=("This destination names no Threads user id. Add it as the destination "
                    "identifier -- GET /me on graph.threads.net returns it for a given token."))
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    try:
        profile = meta.request(meta.threads_url(user_id),
                               params={"fields": "id,username,threads_profile_picture_url"},
                               token=token)
    except meta.TokenExpired as exc:
        return Verdict(status="revoked", detail=str(exc))
    except meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(
            status="needs_permission",
            detail=(f"{exc} For a single-brand deployment, add this Threads account as a tester "
                    f"on the app and accept the invite in the Threads app -- App Review is only "
                    f"needed to post for other people's accounts."))

    found = str(profile.get("id") or "")
    if found and found != user_id:
        return Verdict(
            status="needs_permission",
            detail=(f"This token belongs to Threads profile {found}, not {user_id}. Store the "
                    f"token for the profile this destination names, or correct the id."))
    username = str(profile.get("username") or "")
    return Verdict(
        status="active",
        detail=(f"The token resolves to @{username or user_id}. Threads does not report publish "
                f"permission on this endpoint, so a first publish is the real proof."),
        permissions=("threads_basic", "threads_content_publish"),
        metadata={"threads_user_id": found or user_id, "username": username})


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def publish(target: dict, dest: dict | None = None) -> dict:
    """Publish one approved post to one Threads profile."""
    if not enabled():
        return {"error": ("Publishing to Threads is switched off. Set THREADS_ENABLED=true. The "
                          "approval stands and this destination will publish once it is on.")}

    dest = dest if dest is not None else destination_of(target)
    user_id = _user_id(dest)
    if not user_id:
        return {"error": ("This Threads target names no profile, so there is nowhere to send "
                          "it. Add a Threads profile on /admin/social/destinations.")}

    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            return {"error": blocked, "blocked": True}

    try:
        token = _token(dest)
        text = connectors._text_of(target, "threads")
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    if len(text) > TEXT_LIMIT:
        return {"error": (f"The text is {len(text)} characters and Threads accepts {TEXT_LIMIT}. "
                          f"Edit this destination's text and approve it again.")}

    asset = connectors._asset_of(target)
    if not text and asset is None:
        return {"error": "There is nothing to send: no text and no media."}

    # Shaping failures are permanent and leave as an `error` dict so the job does not retry; the
    # HTTP calls raise so the job's backoff schedules another attempt. See `social.facebook` for
    # the full reasoning -- the rule is the same across this package.
    try:
        form = _container_form(text, asset)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    container = meta.request(meta.threads_url(f"{user_id}/threads"),
                             method="POST", form=form, token=token)
    creation_id = str(container.get("id") or "")
    if not creation_id:
        return {"error": ("Threads accepted the container request but returned no container id, "
                          "so nothing can be published. Nothing was posted.")}

    # Only when there is media to process. A text container is ready immediately, and sleeping
    # here would make every text post take half a minute for nothing.
    if asset is not None:
        time.sleep(_wait_seconds())

    published = meta.request(meta.threads_url(f"{user_id}/threads_publish"),
                             method="POST", form={"creation_id": creation_id}, token=token)
    return _confirm(target, dest, user_id, creation_id, published, token)


def _container_form(text: str, asset: dict | None) -> dict:
    """The container body: a text post, or a media post with a URL Meta can fetch.

    `media_type` is required and is the field that decides what kind of object this is. TEXT with
    no media, IMAGE or VIDEO with a URL. Sending a URL without the matching `media_type` creates
    a text container that silently drops the media, which would publish something the reviewer
    did not approve.
    """
    if asset is None:
        return {"media_type": "TEXT", "text": text}

    kind = str(asset.get("kind") or "").lower()
    url, _why = meta.public_media_url(asset)
    if kind in ("image", "photo"):
        return {"media_type": "IMAGE", "image_url": url, "text": text}
    if kind == "video":
        return {"media_type": "VIDEO", "video_url": url, "text": text}
    raise connectors.ConnectorError(
        f"Threads accepts an image or a video, and this target carries {kind or 'unknown'} "
        f"media. Publish the text without media, or attach a supported kind.")


def _confirm(target: dict, dest: dict | None, user_id: str, creation_id: str,
             published: dict, token: str) -> dict:
    """Turn the publish reply into the contract `publishing` expects.

    The reply carries the post id. A permalink is asked for separately because Threads does not
    return one here and a URL assembled from a username would be a guess -- and a guessed
    permalink in the history is worse than no permalink, because it looks checkable.
    """
    post_id = str(published.get("id") or "")
    if not post_id:
        return {"error": ("Threads accepted the publish request but returned no post id, so "
                          "this publication cannot be confirmed.")}
    url = ""
    try:
        detail = meta.request(meta.threads_url(post_id), params={"fields": "permalink"},
                              token=token)
        url = str(detail.get("permalink") or "")
    except connectors.ConnectorError:
        # The post exists and is confirmed; only its link is missing. Swallowed rather than
        # raised, because raising here would mark a successful publication as failed.
        log.info("threads permalink lookup failed for post=%s", post_id)

    record_post(target, sequence=0, provider_post_id=post_id, published_url=url,
                response_metadata={"threads_user_id": user_id, "creation_id": creation_id})
    return {"external_post_id": post_id, "external_url": url, "draft_kind": "internal"}


# ---------------------------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------------------------

def metrics(target: dict, dest: dict | None = None) -> Metrics:
    """Insights for one published Threads post.

    Threads exposes per-post insights as a metric list rather than fields on the object, so the
    reply is a list of `{name, values:[{value}]}` and is flattened here. Names are kept as Threads
    reports them rather than mapped onto a shared schema, for the reason `Metrics` documents: a
    cross-platform sum of differently-defined numbers means nothing.
    """
    posts = posts_of(target["id"])
    post_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not post_id:
        return Metrics(False, "No Threads post id is recorded for this destination.")

    dest = dest if dest is not None else destination_of(target)
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    try:
        reply = meta.request(
            meta.threads_url(f"{post_id}/insights"),
            params={"metric": "views,likes,replies,reposts,quotes"}, token=token)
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
        elif row.get("total_value") is not None:
            values[name] = int((row.get("total_value") or {}).get("value") or 0)
    if not values:
        return Metrics(False, "Threads returned no insight values for this post yet.")
    return Metrics(True, values=values)


PROVIDER = Provider(
    key="threads",
    label="Threads",
    publish=publish,
    verify=verify,
    readiness=readiness,
    metrics=metrics,
    modes=("api",),
    many_destinations=True,
)
