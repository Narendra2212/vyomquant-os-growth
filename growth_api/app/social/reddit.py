"""Reddit: three integration modes, reported honestly, with a manual route that always works.

THE PROBLEM THIS MODULE IS SHAPED AROUND.

Reddit's API access and its rules for commercial and automated use have changed repeatedly, and
a previously working integration is not evidence that it is permitted now. So the question "may
this organisation publish to Reddit through the API today" cannot be answered by this code. It can
only be answered by a person reading Reddit's current terms, and the honest thing for software to
do is *record that person's answer and act on it* rather than infer one.

That is what `REDDIT_COMMERCIAL_APPROVAL_STATUS` is for, and why the default is to refuse.

THREE MODES, AND `mode()` REPORTS WHICH IS ACTUALLY LIVE.

    disabled  REDDIT_PUBLISH_ENABLED is false. Nothing happens.
    manual    Enabled, but no authorised automated route. Content is prepared and exported for a
              person to post. This is the default whenever authorisation is not recorded.
    api       Enabled, credentials present, AND an explicit approval recorded. Only then does
              anything reach Reddit automatically.

Part 4.1 requires a provider to report the mode genuinely active rather than implying a capability
it lacks, which is why `mode()` exists and why the dashboard prints it next to the platform name.

**Nothing here claims Devvit provides general cross-subreddit posting.** It does not: Devvit apps
have their own application model, their own permissions, and have to be installed by each
community's moderators. A Devvit mode is therefore not offered at all rather than offered as a
near-equivalent of API posting.

WHY `manual` IS A FIRST-CLASS MODE AND NOT A FAILURE.

`readiness().ok` is false in manual mode, so `social.register()` leaves Reddit out of
`publishing.CONNECTORS` and no automated publish is possible -- which is Part 4.2's "mark Reddit
publishing as unavailable" enforced rather than documented. The approval still stands, the target
stays `approved`, and `manual_pack()` produces everything a person needs to post it by hand.

Content is never silently dropped and never silently sent.

WHAT IS DELIBERATELY NOT DONE.

No browser automation, no CAPTCHA handling, no private endpoints. Also **no reading of Reddit's
public `.json` endpoints**, which would be the easy way to fetch a subreddit's rules without
credentials. That is a grey area for commercial use and this module stays out of it: in manual
mode, community rules are recorded by a person on the destination, which the destination model
already supports and which produces a better record anyway because it includes what the person
checked.

THE WHOLE INTEGRATION IS IN THIS MODULE.

The submit, the token exchange and the S3 media lease were moved here verbatim from
`connectors.py`, so Reddit is one file rather than a provider in `social/` wrapping a publisher
somewhere else. `connectors.IMPLEMENTED` no longer carries a reddit entry: the only registration
path is `social.register()`, which is what makes manual mode enforceable by leaving Reddit out of
`publishing.CONNECTORS` entirely.

Shared HTTP, multipart, asset-fetch and text helpers still come from `connectors`. Those are
generic and used by every platform; duplicating them here to finish a move would be the actual
mistake.
"""
from __future__ import annotations

import logging

from .. import connectors
from . import (Metrics, Provider, Readiness, Verdict, mark_posted, pre_publish_block,
               record_post)

log = logging.getLogger(__name__)

#: Values of `REDDIT_COMMERCIAL_APPROVAL_STATUS` that permit automated publishing.
#:
#: An allowlist rather than a denylist, and the difference is the whole safety property: an
#: unrecognised value, a typo, an empty string or a hopeful "pending" all fall through to manual
#: mode. The only way to switch on automated posting is to write one of these exactly, which
#: makes it a deliberate act by someone who went looking for the spelling.
#:
#: `approved` on its own is accepted, as is any value that starts `approved_` -- so a deployment
#: can record `approved_2026-01-31` and keep the date in the variable where it is visible.
APPROVED_PREFIX = "approved"

#: Reddit's own ceiling on a submission title.
TITLE_LIMIT = 300


def approval_status() -> tuple[str, bool]:
    """The recorded commercial-use position, and whether it permits automated publishing.

    Returns the raw string so the dashboard can print exactly what an operator wrote -- including
    "pending" or "not_requested", which are useful things to see. The boolean is computed from
    the allowlist above and never inferred from the presence of credentials: having a client id
    says nothing about being permitted to use it commercially.
    """
    raw = connectors._env("REDDIT_COMMERCIAL_APPROVAL_STATUS")
    if not raw:
        return "", False
    normalised = raw.strip().lower()
    permitted = normalised == APPROVED_PREFIX or normalised.startswith(APPROVED_PREFIX + "_")
    return raw.strip(), permitted


def _credentials_present() -> list[str]:
    """Names of the credential variables that are still empty."""
    return [name for name in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET",
                              "REDDIT_REFRESH_TOKEN") if not connectors._env(name)]


def mode() -> str:
    """Which integration mode is actually live. One of `disabled`, `manual`, `api`."""
    if not connectors._flag("REDDIT_PUBLISH_ENABLED", False):
        return "disabled"
    if _credentials_present():
        return "manual"
    _, permitted = approval_status()
    return "api" if permitted else "manual"


def readiness() -> Readiness:
    """Whether an automated Reddit publish would be attempted, and what stands in the way.

    `ok` is false in `manual` mode on purpose. That is what keeps Reddit out of
    `publishing.CONNECTORS` and makes an automated publish impossible rather than merely
    discouraged. The detail explains the manual route so the state reads as "do this instead"
    rather than "broken".
    """
    current = mode()
    if current == "disabled":
        return Readiness(
            ok=False, mode="disabled",
            detail=("Publishing to Reddit is switched off. Before switching it on, verify this "
                    "organisation's Reddit Data API access and its commercial-use position "
                    "against Reddit's current terms -- a previously working integration is not "
                    "evidence that it is permitted now."))

    missing = _credentials_present()
    status, permitted = approval_status()

    if missing:
        return Readiness(
            ok=False, mode="manual",
            detail=(f"Reddit is in manual mode: {', '.join(missing)} not set, so there is no "
                    f"authorised automated route. Approved content is exported for a person to "
                    f"post; nothing is lost and nothing is sent automatically."))
    if not permitted:
        return Readiness(
            ok=False, mode="manual",
            detail=(f"Reddit is in manual mode: credentials are configured but the commercial-use "
                    f"position is recorded as "
                    f"{('\"' + status + '\"') if status else 'not recorded'}. Automated posting "
                    f"stays off until REDDIT_COMMERCIAL_APPROVAL_STATUS records an explicit "
                    f"approval, because having a client id says nothing about being permitted to "
                    f"use it commercially. Approved content is exported for a person to post."))
    return Readiness(
        ok=True, mode="api",
        detail=(f"Authorised API posting is live; commercial use recorded as \"{status}\". Each "
                f"subreddit's own rules still apply and the API will not report them in advance, "
                f"so a confirmed post id is not a promise the post survived moderation."))


# ---------------------------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------------------------

def verify(dest: dict) -> Verdict:
    """Check the posting account can reach this subreddit, where that can be checked at all.

    In `api` mode this reads the subreddit through the authorised endpoint and reports what it
    found, including whether a post flair is required -- which is a common silent removal cause.

    In `manual` mode it does **not** fall back to Reddit's public `.json` endpoints to get the
    same information without credentials. That would be the easy answer and it is a grey area for
    commercial use, so the verdict says plainly that the rules must be recorded by a person. The
    destination already has fields for exactly that, and a human record of what was checked is
    worth more than a scraped one.
    """
    current = mode()
    if current == "disabled":
        return Verdict(status="disabled",
                       detail="Reddit publishing is switched off (REDDIT_PUBLISH_ENABLED).")
    if current == "manual":
        return Verdict(
            status="unverified",
            detail=("Reddit is in manual mode, so this application cannot check the subreddit "
                    "without authorised API access and deliberately does not read Reddit's "
                    "public endpoints to work around that. Read the community's rules and record "
                    "them below, then confirm that this account may post there."),
            metadata={"integration_mode": "manual"})

    subreddit = _subreddit_of(dest)
    try:
        token = _token(dest.get("org_id"))
        about = connectors._json_request(
            f"https://oauth.reddit.com/r/{subreddit}/about",
            platform="Reddit",
            timeout=connectors._timeout("REDDIT_REQUEST_TIMEOUT_SECONDS", 60),
            headers={"Authorization": f"Bearer {token}"})
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc),
                       metadata={"integration_mode": "api"})

    data = about.get("data") or {}
    if not data:
        return Verdict(status="needs_permission",
                       detail=(f"r/{subreddit} did not resolve. It may be private, banned, or "
                               f"the name may be wrong."),
                       metadata={"integration_mode": "api"})

    flair_required = bool(data.get("link_flair_enabled")) and \
        bool(data.get("submission_type") != "none")
    notes = []
    if data.get("subreddit_type") in ("private", "restricted"):
        notes.append(f"It is {data['subreddit_type']}, so posting may need approval.")
    if flair_required:
        notes.append("Link flair is enabled; a missing flair is a common silent removal.")
    if data.get("over18"):
        notes.append("It is marked over-18.")

    return Verdict(
        status="active",
        detail=(f"r/{subreddit} resolves ({data.get('subscribers') or 0} subscribers). "
                + " ".join(notes)
                + " Reddit does not report a community's own rules through this endpoint, so the "
                  "rules recorded below are still the authority."),
        permissions=("submit",),
        metadata={"integration_mode": "api",
                  "subreddit_type": data.get("subreddit_type") or "",
                  "subscribers": data.get("subscribers") or 0,
                  "link_flair_enabled": flair_required,
                  "over18": bool(data.get("over18"))})


def _subreddit_of(dest: dict) -> str:
    return (dest.get("external_destination_id") or "").lstrip("/").removeprefix("r/")


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def max_subreddits_per_post() -> int:
    """How many subreddits one post may go to in 24 hours (REDDIT_MAX_SUBREDDITS_PER_POST, 3).

    Reddit's spam policy treats the same submission in many communities as spam, and accounts
    are suspended for it, so the cap is enforced here rather than left to good intentions.
    """
    try:
        return max(1, int(connectors._env("REDDIT_MAX_SUBREDDITS_PER_POST") or 3))
    except ValueError:
        return 3


def fan_out_block(target: dict) -> str:
    """A reason this item may not go to one more subreddit now, or ""."""
    from ..db import one
    row = one("""SELECT count(*) AS n FROM social_platform_targets
                  WHERE item_id = %s AND platform = 'reddit' AND id <> %s
                    AND status = 'published'
                    AND published_at > now() - interval '24 hours'""",
              (target.get("item_id"), target.get("id") or 0))
    cap = max_subreddits_per_post()
    if row and int(row["n"]) >= cap:
        return (f"This post already went to {row['n']} subreddit(s) in the last 24 hours, the "
                f"limit is {cap} (REDDIT_MAX_SUBREDDITS_PER_POST). Reddit treats the same post "
                f"in many communities as spam; write a version for this community instead.")
    return ""


def publish(target: dict, dest: dict | None = None) -> dict:
    """Submit to a subreddit, in `api` mode only, after the community gates pass.

    In `manual` mode this is unreachable through the normal path, because `readiness().ok` is
    false and `social.register()` therefore leaves Reddit out of `publishing.CONNECTORS`. It is
    still written to refuse, because a direct call is possible and a function that assumed its
    caller checked would be the one hole in the fence.
    """
    ready = readiness()
    if not ready.ok:
        return {"error": (f"{ready.detail} Export this destination for manual posting from the "
                          f"publishing item instead.")}

    from . import destination_of
    dest = dest if dest is not None else destination_of(target)

    # Reddit is in `social.PROMOTIONAL_CLEARANCE_PLATFORMS`, so this gate additionally requires a
    # recorded answer on whether promotion is permitted here. Part 4.4: membership of a subreddit
    # is not that answer. The platform list decides, not a literal here, so the composer previews
    # the same gate that fires at publish.
    blocked = pre_publish_block(target, dest)
    if blocked:
        # `blocked`, not just an error. On Reddit this is the common case rather than the edge
        # one: an unconfirmed subreddit, a community that forbids promotion, or a minimum gap
        # between promotional posts. None is fixed by trying again.
        return {"error": blocked, "blocked": True}

    if not (target.get("title") or "").strip():
        return {"error": "Reddit requires a title and this destination has none."}

    spread = fan_out_block(target)
    if spread:
        return {"error": spread, "blocked": True}

    subreddit = _subreddit_of(dest) if dest else ""
    if not subreddit:
        # A pre-destination Reddit target took its subreddit from the account's `external_id`.
        # That is still honoured, so nothing created before destinations existed loses its place.
        from ..db import one
        account = one("SELECT external_id FROM social_accounts WHERE id = %s",
                      (target.get("account_id"),))
        subreddit = ((account or {}).get("external_id") or "").lstrip("/").removeprefix("r/")
    if not subreddit:
        return {"error": ("No subreddit is recorded for this destination, so there is nowhere to "
                          "submit it.")}

    result = _submit(target, subreddit)
    if result.get("external_post_id") and dest is not None:
        record_post(target, sequence=0, provider_post_id=result["external_post_id"],
                    published_url=result.get("external_url", ""),
                    response_metadata={"subreddit": _subreddit_of(dest)})
        mark_posted(dest["id"])
    return result


# ---------------------------------------------------------------------------------------------
# the manual route
# ---------------------------------------------------------------------------------------------

def manual_pack(target: dict, dest: dict | None) -> dict:
    """Everything a person needs to post this by hand, and nothing they would have to guess.

    Part 4.2's manual export. It is a dict rather than rendered HTML so the route can present it
    and a test can assert on it without parsing markup.

    The community's rules travel with the content deliberately. An operator posting by hand is
    the person the rules apply to, and putting them on a different page from the text being
    pasted is how a promotional post lands in a community that forbids them.
    """
    subreddit = _subreddit_of(dest) if dest else ""
    title = (target.get("title") or "").strip()
    body = (target.get("body") or "").strip()

    warnings = []
    if len(title) > TITLE_LIMIT:
        warnings.append(f"The title is {len(title)} characters and Reddit accepts "
                        f"{TITLE_LIMIT}.")
    if dest is None:
        warnings.append("This target names no destination, so no subreddit or rules are shown.")
    else:
        blocked = pre_publish_block(target, dest)
        if blocked:
            warnings.append(blocked)

    asset = connectors._asset_of(target)
    return {
        "mode": mode(),
        "subreddit": subreddit,
        "submit_url": (f"https://www.reddit.com/r/{subreddit}/submit" if subreddit else ""),
        "title": title,
        "body": body,
        "media": ({"filename": asset["filename"], "kind": asset["kind"],
                   "bytes": asset.get("bytes")} if asset else None),
        "rules_url": (dest or {}).get("rules_url") or "",
        "guidelines": (dest or {}).get("guidelines") or "",
        "promotional_allowed": bool((dest or {}).get("promotional_allowed")),
        "requires_moderator_approval": bool(
            (dest or {}).get("requires_moderator_approval")),
        "min_hours_between_posts": int((dest or {}).get("min_hours_between_posts") or 0),
        "last_posted_at": (dest or {}).get("last_posted_at"),
        "allowed_content_types": list((dest or {}).get("allowed_content_types") or []),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------------------------
# the submit itself
# ---------------------------------------------------------------------------------------------
# Moved here from `connectors.publish_reddit` so the whole Reddit integration lives in one
# module. The behaviour is unchanged: same endpoints, same field names, same media lease, same
# error mapping. `connectors.IMPLEMENTED` no longer carries a reddit entry, because the only
# registration path for this platform is now `social.register()`, which is what enforces manual
# mode by leaving it out of `publishing.CONNECTORS`.
#
# `_token` is here rather than in `connectors` for the same reason, and because `verify` and
# `metrics` above already needed it: three callers in this module and none anywhere else.

def _token(org_id: int | None = None) -> str:
    """A fresh access token: the account's stored credential first, the environment second.

    THE ORDER IS THE MIGRATION PATH.

    A per-account token stored by the OAuth flow wins, because it is the one that belongs to an
    organisation and the one that can be rotated. `REDDIT_REFRESH_TOKEN` remains as a
    deployment-wide fallback so an existing install keeps working after this lands and migrates
    when somebody clicks Connect.

    Fetched per call rather than cached: a publish is rare, an access token lives an hour, and a
    cache would need invalidation logic whose only purpose is to save one HTTP call on an
    operation that is already uploading a video.
    """
    import base64
    import urllib.parse

    if org_id:
        from . import oauth
        stored = oauth.token_for(org_id, "reddit")
        if stored:
            return stored

    body = urllib.parse.urlencode(
        {"grant_type": "refresh_token",
         "refresh_token": connectors._env("REDDIT_REFRESH_TOKEN")}).encode()
    pair = (f"{connectors._env('REDDIT_CLIENT_ID')}:"
            f"{connectors._env('REDDIT_CLIENT_SECRET')}").encode()
    parsed = connectors._json_request(
        "https://www.reddit.com/api/v1/access_token", method="POST", data=body,
        platform="Reddit",
        timeout=connectors._timeout("REDDIT_REQUEST_TIMEOUT_SECONDS", 60),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Authorization": "Basic " + base64.b64encode(pair).decode()})
    token = parsed.get("access_token")
    if not token:
        raise connectors.ConnectorError(
            "Reddit did not return an access token. The refresh token may have been revoked; "
            "re-authorise the app for the posting account.")
    return str(token)


def _submit(target: dict, subreddit: str) -> dict:
    """Submit to a subreddit, with a media lease first when there is an asset.

    A video or image is uploaded through Reddit's own lease (`/api/media/asset.json` returns
    presigned S3 fields, the bytes go straight to S3, and the returned asset URL is submitted).
    Without an asset it is a self post.

    SUBREDDIT RULES ARE NOT KNOWABLE IN ADVANCE, which `media.PLATFORM_SPECS` already says of
    this platform: "Each subreddit's own rules apply and the API will not tell you in advance."
    A removal for a missing flair, a karma threshold or a posting-frequency rule arrives as a
    successful submit followed by a removal, so a confirmed post id here is not a promise the
    post survived. `metrics` is where that later becomes visible.
    """
    import urllib.parse

    title = (target.get("title") or "").strip()[:300]
    text = connectors._text_of(target, "reddit")
    asset = connectors._asset_of(target)
    timeout = connectors._timeout("REDDIT_REQUEST_TIMEOUT_SECONDS", 120)

    try:
        headers = {"Authorization": f"Bearer {_token(target.get('org_id'))}"}
        fields = {"sr": subreddit, "title": title, "api_type": "json",
                  "resubmit": "false", "sendreplies": "true"}
        if asset is not None and asset.get("kind") == "video":
            video_url = _upload_media(asset, headers, timeout)
            fields.update({"kind": "video", "url": video_url,
                           "video_poster_url": video_url})
        elif asset is not None and asset.get("kind") == "image":
            fields.update({"kind": "image", "url": _upload_media(asset, headers, timeout)})
        else:
            fields.update({"kind": "self", "text": text})
        parsed = connectors._json_request(
            "https://oauth.reddit.com/api/submit", method="POST",
            data=urllib.parse.urlencode(fields).encode(), platform="Reddit", timeout=timeout,
            headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    payload = ((parsed.get("json") or {}).get("data") or {})
    errors = (parsed.get("json") or {}).get("errors") or []
    if errors:
        return {"error": (f"Reddit refused the submission: "
                          f"{connectors._short(str(errors))}. Subreddit rules are enforced at "
                          f"submit time and are not visible to the API in advance.")}
    post_id = payload.get("id") or payload.get("name")
    if not post_id:
        return {"error": ("Reddit accepted the request but reported no post id, so this cannot "
                          "be confirmed as published.")}
    return {"external_post_id": str(post_id),
            "external_url": payload.get("url") or f"https://reddit.com/r/{subreddit}",
            "draft_kind": "internal"}


def _upload_media(asset: dict, headers: dict, timeout: int) -> str:
    """Upload bytes through Reddit's media lease and return the resulting asset URL.

    Two steps by Reddit's design: this application asks for a lease, and the bytes then go to S3
    directly rather than through Reddit. That is also why the upload cannot be collapsed into the
    submit call.
    """
    import urllib.error
    import urllib.parse
    import urllib.request

    payload, filename, mime = connectors._fetch_bytes(
        asset, max_bytes=1024 * 1024 * 1024, platform="Reddit")
    lease = connectors._json_request(
        "https://oauth.reddit.com/api/media/asset.json", method="POST",
        data=urllib.parse.urlencode({"filepath": filename, "mimetype": mime}).encode(),
        platform="Reddit", timeout=timeout,
        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    args = (lease.get("args") or {})
    action = args.get("action") or ""
    if not action:
        raise connectors.ConnectorError(
            "Reddit did not return an upload lease for this file.")
    upload_url = action if action.startswith("http") else "https:" + action
    form = {item["name"]: item["value"] for item in (args.get("fields") or [])
            if isinstance(item, dict) and "name" in item}
    body, content_type = connectors._multipart(form, {"file": (filename, payload, mime)})
    request = urllib.request.Request(upload_url, data=body, method="POST")
    request.add_header("Content-Type", content_type)
    request.add_header("User-Agent",
                       connectors._env("SOCIAL_USER_AGENT") or connectors.DEFAULT_USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status not in (200, 201, 204):
                raise connectors.ConnectorError(
                    f"Reddit's media store refused the upload (HTTP {response.status}).")
    except urllib.error.HTTPError as exc:
        raise connectors.ConnectorError(
            f"Reddit's media store refused the upload (HTTP {exc.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise connectors.ConnectorError(
            f"Reddit's media store could not be reached ({type(exc).__name__}).") from None
    key = form.get("key")
    if not key:
        raise connectors.ConnectorError("Reddit's upload lease carried no object key.")
    return f"{upload_url.rstrip('/')}/{key}"


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    """Score and comment count for the submission, through the authorised endpoint only.

    `score` is upvotes minus downvotes and **can be negative**, which is why it is stored under
    its own name rather than mapped onto a shared `likes` field: a negative "like" count would
    be nonsense, and a post being downvoted is exactly the signal worth seeing.

    `removed` and `locked` are collected too. A Reddit submit can succeed and the post be removed
    by a moderator minutes later, which `readiness()` warns about -- this is where that becomes
    visible rather than remaining a caveat in a docstring.

    In manual mode there is no authorised route, so this is unavailable with the reason. It does
    not fall back to the public `.json` endpoint, for the same reason `verify` does not.
    """
    if mode() != "api":
        return Metrics(False, (f"Reddit is in {mode()} mode, so there is no authorised route to "
                               f"read engagement. A post made by hand can be checked on Reddit."))

    from . import posts_of
    posts = [p["provider_post_id"] for p in posts_of(target["id"]) if p["provider_post_id"]]
    fullname = posts[0] if posts else target.get("external_post_id")
    if not fullname:
        return Metrics(False, "No Reddit submission id is recorded for this destination.")
    # Reddit identifies a link submission as `t3_<id>`. A stored bare id is prefixed rather than
    # rejected, because the submit path has recorded both shapes over time.
    if not str(fullname).startswith("t3_"):
        fullname = f"t3_{fullname}"

    try:
        token = _token(target.get("org_id"))
        parsed = connectors._json_request(
            f"https://oauth.reddit.com/api/info?id={fullname}", platform="Reddit",
            timeout=connectors._timeout("REDDIT_REQUEST_TIMEOUT_SECONDS", 60),
            headers={"Authorization": f"Bearer {token}"})
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    children = ((parsed.get("data") or {}).get("children") or [])
    if not children:
        return Metrics(False, (f"Reddit returned nothing for {fullname}. The post may have been "
                               f"deleted."))
    data = children[0].get("data") or {}
    values = {"score": int(data.get("score") or 0),
              "comments": int(data.get("num_comments") or 0),
              "crossposts": int(data.get("num_crossposts") or 0),
              "removed": 1 if data.get("removed_by_category") else 0,
              "locked": 1 if data.get("locked") else 0}
    ratio = data.get("upvote_ratio")
    if isinstance(ratio, (int, float)):
        # Stored as a percentage because the metrics column holds integers; a float would be
        # silently truncated to 0 by `_clean_metrics` for every value below 1.
        values["upvote_ratio_pct"] = int(round(float(ratio) * 100))
    return Metrics(True, values=values)


PROVIDER = Provider(
    key="reddit",
    label="Reddit",
    publish=publish,
    verify=verify,
    readiness=readiness,
    metrics=metrics,
    # 'manual' is listed as a route because it is one: an operator chooses it on the destination
    # when a community has no authorised automated path even though others do.
    modes=("api", "manual"),
    many_destinations=True,
)
