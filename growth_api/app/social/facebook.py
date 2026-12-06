"""Facebook Page publishing through the Graph API.

PROVENANCE AND LICENSING. Written against Meta's own documentation --
https://developers.facebook.com/docs/pages-api/ and
https://developers.facebook.com/docs/graph-api/reference/page/feed -- and not adapted from any
existing client.

WHAT THIS CAN AND CANNOT POST TO.

A **Page**, and nothing else. Meta removed the ability to publish to a personal profile years
ago, and Group publishing needs a separate permission the app does not request. So a destination
here is always a Page id, and `verify` resolving that Page is what proves the token belongs to
it.

TEXT ALONE IS A REAL POST, WHICH MAKES THIS THE SIMPLEST META PROVIDER.

`POST /{page-id}/feed` with a `message` publishes immediately and returns the post id. No
container, no public media URL, no processing wait -- the things that make Instagram and Threads
two-call providers. When the target carries an image the call moves to `/{page-id}/photos`,
which does need a URL Meta can fetch, for the reason `meta.public_media_url` explains.

THE TOKEN IS THE WHOLE OPERATIONAL STORY.

A Page access token minted in Graph API Explorer lasts about an hour, which is long enough to
test and short enough to look like a broken integration the next morning. The durable form is a
Page token derived from a **long-lived user token**, which does not expire:

    1. short-lived user token          (Graph API Explorer)
    2. GET /oauth/access_token?grant_type=fb_exchange_token   -> ~60-day user token
    3. GET /me/accounts                                       -> per-Page token, non-expiring

`exchange_for_page_token` does steps 2 and 3 in one call so an operator does not have to, and
`readiness` says plainly which kind of token is configured when it can tell. A token that dies
quietly is the failure this module works hardest to prevent, because the symptom is "posts
stopped" with no error anybody sees.

WHY THE VARIABLES ARE STILL NAMED FB_*.

`FB_PAGE_ID` and `FB_PAGE_TOKEN` predate this module: they are already in
`safe.FIRST_PARTY_SECRET_ENVS`, in `scripts/aws_set_secrets.sh` and in the n8n publisher
workflow. Renaming them to match this file would break a deployment's stored secrets to satisfy a
naming preference, so they keep their names and the switch is `FACEBOOK_ENABLED` to match the
other providers in this package.
"""
from __future__ import annotations

import logging

from .. import connectors
from ..db import one
from . import (Metrics, Provider, Readiness, Verdict, destination_of, meta, posts_of,
               pre_publish_block, record_post)

log = logging.getLogger(__name__)

#: Longest message a Page post accepts. Documented by Meta, and enforced before the call so an
#: over-long post is refused with an explanation rather than by a 400.
MESSAGE_LIMIT = 63206

#: Fields `verify` asks for. `name` and `link` are what a verdict shows a human; `id` is what
#: proves the token resolves to the Page the destination names.
PAGE_FIELDS = "id,name,link"


def enabled() -> bool:
    """Whether Facebook may be published to at all. False unless explicitly switched on."""
    return connectors._flag("FACEBOOK_ENABLED", False)


def _page_id(dest: dict | None) -> str:
    """The Page this destination posts to, or the deployment-wide fallback.

    A destination's own id wins. `FB_PAGE_ID` exists for the pre-destination arrangement the n8n
    workflow used and is honoured so switching this module on does not strand it.
    """
    if dest and (dest.get("external_destination_id") or "").strip():
        return str(dest["external_destination_id"]).strip()
    return connectors._env("FB_PAGE_ID")


def _account_for(dest: dict | None) -> dict | None:
    """The account row behind this destination, read the way every provider here reads it.

    A destination carries `social_account_id`, not the account itself, so the row is fetched
    rather than assumed present on the dict -- `social.destination()` returns the destination
    columns alone.
    """
    if not dest or not dest.get("social_account_id"):
        return None
    return one("SELECT * FROM social_accounts WHERE id = %s", (dest["social_account_id"],))


def _token(dest: dict | None) -> str:
    return meta.resolve_token(dest, _account_for(dest),
                              env_name="FB_PAGE_TOKEN", label="Facebook Page")


# ---------------------------------------------------------------------------------------------
# readiness
# ---------------------------------------------------------------------------------------------

def readiness() -> Readiness:
    """Whether a Facebook publish would be attempted, and the reason when it would not.

    A per-destination token means Facebook can be ready without `FB_PAGE_TOKEN` set at all, the
    same way Discord is ready for webhooks without a bot token. So the absence of the environment
    variable is reported as information rather than as a fault.
    """
    if not enabled():
        return Readiness(
            ok=False, mode="",
            detail=("Publishing to Facebook is switched off. Set FACEBOOK_ENABLED=true once a "
                    "Page token is configured. Approved content waits; nothing is lost by "
                    "leaving it off."))
    from .. import crypto
    if not crypto.available():
        return Readiness(
            ok=False, mode="",
            detail=("Facebook Page tokens are credentials and are stored encrypted, and no "
                    "encryption key is configured. " + crypto.unavailable_reason()))
    has_env = bool(connectors._env("FB_PAGE_TOKEN"))
    return Readiness(
        ok=True, mode="page",
        detail=("Page publishing is ready on Graph "
                + meta.graph_version()
                + ". " + ("FB_PAGE_TOKEN is set as a deployment-wide fallback; a destination "
                          "with its own stored token takes precedence."
                          if has_env else
                          "No FB_PAGE_TOKEN is set, so each destination must carry its own "
                          "stored Page token.")))


def mode() -> str:
    return "page" if enabled() else "disabled"


# ---------------------------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------------------------

def verify(dest: dict) -> Verdict:
    """Resolve the Page with this token and report what was found.

    A `GET /{page-id}` that succeeds with a Page token proves two things at once: the token is
    live, and it belongs to this Page. That is the whole permission check available here --
    **Graph does not report publish permission on this endpoint**, so the verdict says so rather
    than implying a first post will succeed. The same honesty `social.discord.verify` applies to
    bot mode, for the same reason.

    A dead token lands as `revoked` rather than `needs_permission`, because the two want
    different actions from a person: reconnect versus grant.
    """
    if not enabled():
        return Verdict(status="disabled",
                       detail="Facebook publishing is switched off (FACEBOOK_ENABLED).")

    page_id = _page_id(dest)
    if not page_id:
        return Verdict(
            status="needs_permission",
            detail=("This destination names no Page id. Add the numeric Page id as the "
                    "destination identifier."))
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    try:
        page = meta.request(meta.graph_url(page_id), params={"fields": PAGE_FIELDS}, token=token)
    except meta.TokenExpired as exc:
        return Verdict(status="revoked", detail=str(exc))
    except meta.RateLimited as exc:
        return Verdict(status="unverified", detail=str(exc))
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    found = str(page.get("id") or "")
    if found and found != page_id:
        # The token resolved, but to a different Page. Refused rather than accepted, because
        # publishing would then go somewhere the destination does not name.
        return Verdict(
            status="needs_permission",
            detail=(f"This token belongs to Page {found}, not {page_id}. Store the token for the "
                    f"Page this destination names, or correct the id."))
    return Verdict(
        status="active",
        detail=(f"The token resolves to \"{page.get('name') or page_id}\". Graph does not report "
                f"publish permission on this endpoint, so a first publish is the real proof."),
        permissions=("pages_manage_posts",),
        metadata={"page_id": found or page_id,
                  "page_name": page.get("name") or "",
                  "page_link": page.get("link") or ""})


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def publish(target: dict, dest: dict | None = None) -> dict:
    """Publish one approved post to one Facebook Page.

    Reached only from `publishing.publish_target`, which has already established that this target
    is approved, compliant and claimed. Nothing here re-opens any of that.
    """
    if not enabled():
        return {"error": ("Publishing to Facebook is switched off. Set FACEBOOK_ENABLED=true. "
                          "The approval stands and this destination will publish once it is on.")}

    dest = dest if dest is not None else destination_of(target)
    page_id = _page_id(dest)
    if not page_id:
        return {"error": ("This Facebook target names no Page, so there is nowhere to send it. "
                          "Add a Page on /admin/social/destinations.")}

    # The destination gates: verified, confirmed by a named person, the frequency window elapsed,
    # and the duplicate check. A Page is the organisation's own channel, so the cross-destination
    # rule does not apply -- see `social.OWNED_CHANNEL_PLATFORMS`.
    if dest is not None:
        blocked = pre_publish_block(target, dest)
        if blocked:
            # `blocked`, not an error: nothing about Facebook is wrong and a retry would produce
            # the same refusal until a person acts.
            return {"error": blocked, "blocked": True}

    try:
        token = _token(dest)
        text = connectors._text_of(target, "facebook")
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    if len(text) > MESSAGE_LIMIT:
        return {"error": (f"The message is {len(text)} characters and a Page post accepts "
                          f"{MESSAGE_LIMIT}. Edit this destination's text and approve it again.")}

    asset = connectors._asset_of(target)
    if not text and asset is None:
        return {"error": "There is nothing to send: no text and no media."}

    # PERMANENT VERSUS TRANSIENT, AND WHY THEY LEAVE DIFFERENTLY.
    #
    # Everything shaped before the call -- an over-long message, an unfetchable asset -- is
    # permanent, and Part 14 forbids retrying a permanent error. Those return an `error` dict,
    # which `publish_target` records without re-raising, so the job does not retry.
    #
    # The call itself raising is transient: a 500, a timeout, a throttle. Those propagate, and
    # `publish_target` marks the target failed *and* re-raises so the job's backoff schedules
    # another attempt.
    try:
        endpoint, form = _call_for(page_id, text, asset)
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    created = meta.request(endpoint, method="POST", form=form, token=token)
    return _confirm(target, dest, page_id, created)


def _call_for(page_id: str, text: str, asset: dict | None) -> tuple[str, dict]:
    """The endpoint and form body for this post.

    Two endpoints rather than one with an optional field, because Graph treats them as different
    objects: `/feed` creates a status and `/photos` creates a photo whose caption is the text. A
    photo posted through `/feed` with a `url` field is silently published as a link preview
    instead, which is not what a reviewer approved.
    """
    if asset is None:
        return meta.graph_url(f"{page_id}/feed"), {"message": text}

    kind = str(asset.get("kind") or "").lower()
    if kind and kind not in ("image", "photo"):
        # Video needs Meta's resumable upload session, which is a different protocol and not
        # built here. Refused by name rather than attempted and failed obscurely.
        raise connectors.ConnectorError(
            f"This target carries {kind} media. Publishing video to a Page needs Meta's "
            f"resumable upload session, which this integration does not implement. Publish the "
            f"text without media, or post the video by hand.")
    url, _why = meta.public_media_url(asset)
    # `published=true` posts it now. The approval gate upstream is what decides whether it should
    # be posted at all, so there is nothing for an unpublished Page draft to add here.
    return meta.graph_url(f"{page_id}/photos"), {"url": url, "caption": text,
                                                 "published": "true"}


def _confirm(target: dict, dest: dict | None, page_id: str, created: dict) -> dict:
    """Turn Graph's reply into the contract `publishing` expects.

    `/feed` returns `id` as `{page-id}_{post-id}`; `/photos` returns `id` for the photo and
    `post_id` for the Page post it created. `post_id` is preferred where present because it is
    the thing a human can open, and the photo id is not.

    No id means no confirmation, which means `publish_target` records a failure rather than a
    publication. The post may well exist; saying "published" without an id would put a row in the
    history that nobody can open.
    """
    post_id = str(created.get("post_id") or created.get("id") or "")
    if not post_id:
        return {"error": ("Facebook accepted the request but returned no post id, so this "
                          "publication cannot be confirmed.")}
    url = f"https://www.facebook.com/{post_id}"
    record_post(target, sequence=0, provider_post_id=post_id, published_url=url,
                response_metadata={"page_id": page_id,
                                   "photo_id": str(created.get("id") or "")})
    return {"external_post_id": post_id, "external_url": url, "draft_kind": "internal"}


# ---------------------------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------------------------

def metrics(target: dict, dest: dict | None = None) -> Metrics:
    """Reactions, comments and shares on the published post.

    The summary counts rather than Page Insights. Insights needs `read_insights`, which this app
    does not request, and the three counts below are the engagement an operator actually compares
    across platforms. `shares` is absent from Graph's reply when a post has none, which is why it
    is read with a default rather than assumed present.
    """
    posts = posts_of(target["id"])
    post_id = posts[0]["provider_post_id"] if posts else target.get("external_post_id")
    if not post_id:
        return Metrics(False, "No Facebook post id is recorded for this destination.")

    dest = dest if dest is not None else destination_of(target)
    try:
        token = _token(dest)
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    try:
        row = meta.request(
            meta.graph_url(str(post_id)),
            params={"fields": "likes.summary(true),comments.summary(true),shares"},
            token=token)
    except meta.TokenExpired as exc:
        return Metrics(False, str(exc))
    except meta.RateLimited as exc:
        return Metrics(False, str(exc))
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    return Metrics(True, values={
        "reactions": int(((row.get("likes") or {}).get("summary") or {}).get("total_count") or 0),
        "comments": int(((row.get("comments") or {}).get("summary")
                         or {}).get("total_count") or 0),
        "shares": int((row.get("shares") or {}).get("count") or 0),
    })


# ---------------------------------------------------------------------------------------------
# the token exchange an operator would otherwise do by hand
# ---------------------------------------------------------------------------------------------

def exchange_for_page_token(short_lived_user_token: str, page_id: str) -> tuple[str, str]:
    """Turn a short-lived user token into a non-expiring Page token. Returns (token, note).

    This exists because the alternative is an operator pasting an hour-long token and the
    integration dying overnight, which presents as "it stopped working" with nothing in any log.
    Both steps are Meta's documented exchange:

      GET /oauth/access_token?grant_type=fb_exchange_token   -> long-lived user token
      GET /me/accounts                                       -> Page tokens, non-expiring

    `FB_APP_ID` and `FB_APP_SECRET` are required because the first step is an app-authenticated
    call. They are read here and nowhere else in this module: publishing never needs them, and a
    module that holds an app secret for a path it does not use is a larger blast radius for no
    benefit.
    """
    app_id = connectors._env("FB_APP_ID")
    app_secret = connectors._env("FB_APP_SECRET")
    if not app_id or not app_secret:
        raise connectors.ConnectorError(
            "FB_APP_ID and FB_APP_SECRET are needed to exchange a short-lived token for a "
            "durable Page token. Both are on the app's Basic Settings page.")
    if not (short_lived_user_token or "").strip():
        raise connectors.ConnectorError("No user token was supplied to exchange.")

    exchanged = meta.request(
        meta.graph_url("oauth/access_token"),
        params={"grant_type": "fb_exchange_token", "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": short_lived_user_token.strip()})
    long_lived = str(exchanged.get("access_token") or "")
    if not long_lived:
        raise connectors.ConnectorError(
            "Meta did not return a long-lived user token for that exchange.")

    accounts = meta.request(meta.graph_url("me/accounts"),
                            params={"fields": "id,name,access_token"}, token=long_lived)
    for row in accounts.get("data") or []:
        if str(row.get("id") or "") == str(page_id):
            page_token = str(row.get("access_token") or "")
            if not page_token:
                raise connectors.ConnectorError(
                    f"Meta listed Page {page_id} but returned no token for it, which means this "
                    f"user has no content role on it.")
            return page_token, (f"Page token for \"{row.get('name') or page_id}\", derived from a "
                                f"long-lived user token. Tokens obtained this way do not expire.")
    listed = ", ".join(str(r.get("id")) for r in (accounts.get("data") or [])) or "none"
    raise connectors.ConnectorError(
        f"Page {page_id} is not among the Pages this user administers (found: {listed}). Check "
        f"the Page id, and that this user has a content role on it.")


PROVIDER = Provider(
    key="facebook",
    label="Facebook Page",
    publish=publish,
    verify=verify,
    readiness=readiness,
    metrics=metrics,
    modes=("api",),
    many_destinations=True,
)
