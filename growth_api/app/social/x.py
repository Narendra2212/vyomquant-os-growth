"""X publishing with threads: split, publish in order, resume only what is missing.

WHAT THIS ADDS OVER `connectors.publish_x`.

That function posts one tweet and is unchanged. It stays as the single-post path for every target
created before destinations existed, and this module is the threading path. The split is not
duplication: a thread is a different operation with a different failure mode, and folding it into
a function whose contract is "one post, one id" would make the partial-failure case unexpressible.

Everything expensive about X is reused rather than reimplemented: `connectors.x_post_estimate`,
`creative.budget_refusal` and `creative.record_usage` are the same cost gate, so one budget covers
generation and distribution instead of two that disagree.

THE COST GATE RUNS ON THE WHOLE THREAD, BEFORE THE FIRST POST.

A five-post thread costs five posts. Estimating one and sending five is how an application
overruns a budget while believing it checked. So the estimate is the sum over every part that
still needs sending, and `budget_refusal` sees that total before anything leaves the process.

Spend is recorded per post, *after* each is confirmed. That matters for a resumed thread: the
three posts that already landed were already recorded, so resuming charges for the two that are
new and not for all five again.

HOW A THREAD RESUMES WITHOUT DUPLICATING.

`social_platform_post_data` holds one row per post, keyed `(target_id, sequence)` with a unique
index. The publish loop walks sequence numbers in order:

    sequence already recorded  -> skip it, and carry its id forward as the reply target
    sequence missing           -> send it as a reply to the previous id, then record it

So "resume only the missing posts" is a property of the schema rather than of this loop's care.
`social.record_post` returns `None` on conflict instead of raising, which is what makes a double
call harmless.

A PARTIAL THREAD IS A FAILURE, NOT A PUBLICATION.

If post three of five fails, posts one and two stay recorded and the target is marked `failed`
with an error naming how far it got. It is deliberately *not* reported as published even though
the head post exists and is publicly visible: a target marked `published` is one nobody will
retry, and a thread that stops mid-argument is worse than one that is visibly incomplete in the
dashboard. When a retry completes the remaining posts, the head id is returned and the target
becomes `published` then.

MEDIA GOES ON THE HEAD POST ONLY.

X's upload is a three-call chunked sequence -- INIT, APPEND per chunk, FINALIZE -- on a different
host from the posts endpoint, and a video then needs polling until its `processing_info` reports
`succeeded`. All of that happens once, before the thread starts, and the resulting `media_id` is
attached to the first post.

Attaching it to the head rather than to every post is a deliberate choice: X shows a thread's
media against the post that carries it, and repeating one image down five replies is not what any
author means by "a thread with a chart in it".

A FAILED UPLOAD IS A FAILED PUBLISH, NOT A TEXT-ONLY ONE.

If the upload cannot be completed the whole publish is refused. Publishing the text without its
image would be publishing something the reviewer did not approve -- they approved a post with a
chart in it -- and silently dropping media is the failure mode this module previously avoided by
refusing media altogether.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse

from .. import connectors, creative, media
from . import (Metrics, Provider, Readiness, Verdict, destination_of, mark_posted, posts_of,
               pre_publish_block, record_post)

log = logging.getLogger(__name__)

#: X's own API host for v2.
API_BASE = "https://api.x.com/2"

#: Longest a single post may be, read from `media.PLATFORM_SPECS` rather than written here so
#: there is one table of platform limits. Falls back to the documented 280 if the spec is absent.
def post_limit() -> int:
    spec = media.PLATFORM_SPECS.get("x")
    return int(getattr(spec, "text_limit", 0) or 280)


#: Most posts one thread may contain. A ceiling rather than a limit X imposes: a runaway split
#: on a 40,000-character body would otherwise try to send 150 billable posts. An operator who
#: genuinely wants more raises it deliberately.
def max_posts() -> int:
    try:
        return max(1, int(connectors._env("X_MAX_THREAD_POSTS", "25")))
    except ValueError:
        return 25


#: An explicit split marker an operator can put in the body. A line containing only three or
#: more hyphens. Explicit beats inferred: when this is present the split is exactly where the
#: author put it, and the auto-splitter is not consulted at all.
SPLIT_MARKER = re.compile(r"^\s*-{3,}\s*$", re.MULTILINE)


class ThreadTooLong(connectors.ConnectorError):
    """The body cannot be split into valid posts within the configured ceiling."""


# ---------------------------------------------------------------------------------------------
# splitting
# ---------------------------------------------------------------------------------------------

def split_thread(text: str, *, limit: int | None = None, cap: int | None = None) -> list[str]:
    """Split a body into posts that each fit X's limit, preserving the author's order.

    Two modes, and the first one wins whenever it applies:

    **Explicit.** If the body contains a line of three or more hyphens, that is where the author
    chose to break, and the split is exactly there. A part that is still over the limit is an
    error rather than something to re-split, because silently re-splitting an explicit break
    produces a thread the author did not write.

    **Inferred.** Otherwise the text is cut only at a paragraph break, a sentence end or a word
    boundary -- never mid-word, and never mid-sentence while a sentence boundary was available --
    and the resulting pieces are then packed *greedily*, so a post is filled before a new one is
    started.

    Greedy packing means two short paragraphs that both fit will share one post. That is
    deliberate, and the reason is money: X bills per post, so a splitter that honoured every
    paragraph break would turn a six-paragraph note into six charges when two would carry it. An
    author who wants a specific shape has the explicit marker above, which is exactly what it is
    for.

    No numbering is added. "1/5" is conventional but it is *content*, and a function that edits
    approved text is a function that publishes something no reviewer saw. An operator who wants
    numbering writes it.
    """
    limit = limit or post_limit()
    cap = cap or max_posts()
    text = (text or "").strip()
    if not text:
        return []

    if SPLIT_MARKER.search(text):
        parts = [p.strip() for p in SPLIT_MARKER.split(text)]
        parts = [p for p in parts if p]
        over = [i for i, p in enumerate(parts) if len(p) > limit]
        if over:
            raise ThreadTooLong(
                f"Post {over[0] + 1} of this thread is {len(parts[over[0]])} characters and X "
                f"accepts {limit}. The thread is split where you put the '---' markers, so "
                f"shorten that part or add another marker inside it.")
        _check_cap(parts, cap)
        return parts

    parts = _pack(text, limit)
    _check_cap(parts, cap)
    return parts


def _check_cap(parts: list[str], cap: int) -> None:
    if len(parts) > cap:
        raise ThreadTooLong(
            f"This body splits into {len(parts)} posts and the ceiling is {cap}. X bills per "
            f"post, so a thread this long is refused rather than sent: shorten it, or raise "
            f"X_MAX_THREAD_POSTS deliberately.")


def _pack(text: str, limit: int) -> list[str]:
    """Break at the coarsest boundary that fits, then pack the pieces greedily.

    Paragraph, then sentence, then word: the order decides *where a cut is allowed*, which is
    what keeps an inferred split readable. `_append` then fills each post before starting the
    next, which is what keeps the number of billable posts down.
    """
    parts: list[str] = []
    for block in [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]:
        if len(block) <= limit:
            _append(parts, block, limit)
            continue
        for sentence in _sentences(block):
            if len(sentence) <= limit:
                _append(parts, sentence, limit)
            else:
                for chunk in _words(sentence, limit):
                    _append(parts, chunk, limit)
    return parts


def _append(parts: list[str], piece: str, limit: int) -> None:
    """Add `piece` to the last part when it fits there, otherwise start a new one."""
    if parts and len(parts[-1]) + 1 + len(piece) <= limit:
        parts[-1] = f"{parts[-1]} {piece}"
    else:
        parts.append(piece)


def _sentences(block: str) -> list[str]:
    # Split after . ! or ? followed by whitespace. Deliberately simple: a cleverer splitter gets
    # abbreviations wrong, and the fallback to word packing already handles anything oversized.
    pieces = re.split(r"(?<=[.!?])\s+", block)
    return [p.strip() for p in pieces if p.strip()]


def _words(sentence: str, limit: int) -> list[str]:
    out: list[str] = []
    current = ""
    for word in sentence.split():
        # A single word longer than the limit is hard-cut, because there is no boundary inside
        # it and refusing the whole thread over one URL would be worse.
        while len(word) > limit:
            if current:
                out.append(current)
                current = ""
            out.append(word[:limit])
            word = word[limit:]
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= limit:
            current = f"{current} {word}"
        else:
            out.append(current)
            current = word
    if current:
        out.append(current)
    return out


# ---------------------------------------------------------------------------------------------
# readiness and verification
# ---------------------------------------------------------------------------------------------

def readiness() -> Readiness:
    """Whether a thread would be attempted, and what is missing when it would not.

    Delegates to `connectors.readiness("x")`, which already requires the credentials *and* a
    configured per-post rate. One function decides whether X is usable, so the dashboard and the
    publish path cannot disagree.
    """
    ok, detail = connectors.readiness("x")
    return Readiness(ok=ok, detail=detail, mode="api-threads" if ok else "")


def mode() -> str:
    return "api-threads" if connectors.readiness("x")[0] else "disabled"


def verify(dest: dict) -> Verdict:
    """Confirm the token works and report the handle it posts as.

    `GET /2/users/me` is the cheapest call that proves the credential: it needs only `users.read`,
    which the posting scopes already include, and it returns the handle so an operator can see
    *which* account this destination actually publishes as. That is worth checking separately
    from the destination name, because a mislabelled account is how a technical thread ends up on
    the brand-news handle.
    """
    ok, detail = connectors.readiness("x")
    if not ok:
        return Verdict(status="unverified", detail=detail)
    try:
        token = connectors._x_token(dest.get("org_id"))
        parsed = connectors._json_request(
            f"{API_BASE}/users/me", platform="X",
            timeout=connectors._timeout("X_REQUEST_TIMEOUT_SECONDS", 60),
            headers={"Authorization": f"Bearer {token}"})
    except connectors.ConnectorError as exc:
        return Verdict(status="needs_permission", detail=str(exc))

    data = parsed.get("data") or {}
    handle = str(data.get("username") or "")
    if not handle:
        return Verdict(status="unverified",
                       detail="X did not report a username for this credential.")
    recorded = (dest.get("external_destination_id") or "").lstrip("@")
    if recorded and recorded.lower() != handle.lower():
        return Verdict(
            status="needs_permission",
            detail=(f"This destination is recorded as @{recorded} but the configured credential "
                    f"posts as @{handle}. Correct the destination, or point the credential at "
                    f"the right account, before publishing."),
            metadata={"actual_handle": handle})
    return Verdict(
        status="active",
        detail=f"The credential posts as @{handle}.",
        permissions=("tweet.write", "users.read"),
        metadata={"handle": handle, "user_id": str(data.get("id") or "")})


# ---------------------------------------------------------------------------------------------
# publishing
# ---------------------------------------------------------------------------------------------

def publish(target: dict, dest: dict | None = None) -> dict:
    """Publish one approved target as a single post or a thread.

    Reached only from `publishing.publish_target`, which has already established that this target
    is approved, compliant and claimed.
    """
    ok, why = connectors.readiness("x")
    if not ok:
        return {"error": why}

    dest = dest if dest is not None else destination_of(target)

    # A no-op for a pre-destination target, which has no community record to check.
    blocked = pre_publish_block(target, dest)
    if blocked:
        # `blocked`, not just an error. X bills per post, so a retry loop against a refusal that
        # is a rule rather than a fault would be the one failure mode that costs money.
        return {"error": blocked, "blocked": True}

    try:
        parts = split_thread(connectors._text_of(target, "x"))
    except connectors.ConnectorError as exc:
        # Permanent: the body is not going to shorten on a retry.
        return {"error": str(exc)}
    if not parts:
        return {"error": "X requires text and this destination has none."}

    already = {p["sequence"]: p for p in posts_of(target["id"])}
    pending = [i for i in range(len(parts)) if i not in already]
    if not pending:
        # Every post exists: a previous attempt completed and the result was lost before the
        # target row was updated. Report the head id so the target settles as published rather
        # than being sent again.
        head = already.get(0)
        if head:
            return {"external_post_id": head["provider_post_id"],
                    "external_url": head["published_url"] or _url(head["provider_post_id"]),
                    "draft_kind": "internal"}
        return {"error": "This thread has recorded posts but no head post, which should not "
                         "happen; inspect social_platform_post_data for this destination."}

    # The cost gate, over everything still to send. See the module docstring.
    per_post = [connectors.x_post_estimate(parts[i]) for i in pending]
    if any(e is None for e in per_post):
        return {"error": ("X_USD_PER_POST is not set, so this thread's cost could not be "
                          "determined. Nothing was sent.")}
    total = sum(e for e in per_post if e is not None)
    refusal = creative.budget_refusal(target["org_id"], "x", None, total)
    if refusal:
        return {"error": (f"{refusal} This thread would be {len(pending)} post(s) at a total "
                          f"estimate of {total:.4f} USD.")}

    timeout = connectors._timeout("X_REQUEST_TIMEOUT_SECONDS", 120)
    try:
        token = connectors._x_token(target.get("org_id"))
    except connectors.ConnectorError as exc:
        return {"error": str(exc)}

    # Uploaded once, before the thread starts, and attached to the head post only -- X shows a
    # thread's media against the post carrying it, and repeating one chart down five replies is
    # not what an author means. Skipped entirely when the head is already published, because the
    # media went up with it and a resumed thread must not pay for a second upload.
    media_ids: list[str] = []
    asset = connectors._asset_of(target)
    if asset is not None and 0 not in already:
        try:
            media_ids = [upload_media(asset, token=token, timeout=timeout)]
        except connectors.ConnectorError as exc:
            # A refusal rather than a text-only post: the reviewer approved a post with this
            # image in it.
            return {"error": (f"The media could not be uploaded, so nothing was posted. {exc}")}

    previous_id = already[0]["provider_post_id"] if 0 in already else None
    sent = 0
    for index, part in enumerate(parts):
        if index in already:
            previous_id = already[index]["provider_post_id"]
            continue
        try:
            post_id = _send(part, reply_to=previous_id, token=token, timeout=timeout,
                            account=_account_of(target, dest),
                            media_ids=media_ids if index == 0 else None)
        except connectors.ConnectorError as exc:
            return _partial(target, index, len(parts), sent, str(exc))

        record_post(target, sequence=index, provider_post_id=post_id,
                    published_url=_url(post_id),
                    response_metadata={"reply_to": previous_id or "", "part": index + 1,
                                       "of": len(parts)})
        creative.record_usage(
            org_id=target["org_id"], provider="x", operation_type="post_published",
            request_reference=f"x:target:{target['id']}:seq:{index}",
            units=1, unit="post", estimated=per_post[pending.index(index)],
            metadata={"platform": "x", "thread_part": index + 1, "thread_of": len(parts)})
        previous_id = post_id
        sent += 1

    head = posts_of(target["id"])[0]
    mark_posted(dest["id"] if dest else None)
    return {"external_post_id": head["provider_post_id"],
            "external_url": head["published_url"] or _url(head["provider_post_id"]),
            "draft_kind": "internal"}


def _partial(target: dict, index: int, total: int, sent: int, detail: str) -> dict:
    """Report a thread that stopped part-way, without claiming a publication.

    Returned as an error so `publishing.publish_target` marks the target `failed`. The posts that
    did land stay in `social_platform_post_data`, so a retry resumes from here rather than
    starting again -- which is the whole reason this is a failure rather than a success with a
    note.
    """
    log.warning("x thread target=%s stopped at part %s/%s", target["id"], index + 1, total)
    return {"error": (f"The thread stopped at post {index + 1} of {total}. "
                      f"{'The ' + str(index) + ' earlier post(s) are published and recorded; a '
                         'retry will send only the rest and will not repeat them. '
                       if index else ''}"
                      f"{detail}")}


def _account_of(target: dict, dest: dict | None) -> dict:
    """The account row this target posts from, for the community id if one is recorded."""
    from ..db import one
    account_id = target.get("account_id") or (dest or {}).get("social_account_id")
    account = (one("SELECT * FROM social_accounts WHERE id = %s", (account_id,)) or {}
               if account_id else {})
    community = community_of(dest)
    if community:
        # A destination that *is* a community wins over the account-wide and env defaults: the
        # operator chose this place, and one X account posts to its timeline and to several
        # communities as separate destinations.
        account = {**account, "community_id": community}
    return account


def community_of(dest: dict | None) -> str:
    """The X Community id this destination posts into, or "" for the account's own timeline.

    A destination is a community when its type is `group` (or `community` in its metadata), and
    its identifier is the numeric community id from the community's URL
    (x.com/i/communities/<id>). The id is checked to be numeric, because X answers a malformed
    community id by rejecting the whole post.
    """
    if not dest:
        return ""
    meta_id = str((dest.get("metadata") or {}).get("community_id") or "").strip()
    if meta_id.isdigit():
        return meta_id
    if dest.get("destination_type") == "group":
        ident = str(dest.get("external_destination_id") or "").strip().rstrip("/")
        ident = ident.rsplit("/", 1)[-1]
        return ident if ident.isdigit() else ""
    return ""


# ---------------------------------------------------------------------------------------------
# media upload
# ---------------------------------------------------------------------------------------------

#: X's upload host. A different endpoint from the posts API, which is why this is a separate
#: constant rather than a path under `API_BASE`.
UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"

#: Bytes per APPEND call. X documents a 5 MB per-chunk ceiling; 4 MB leaves room for the
#: multipart envelope without a second round of arithmetic at the boundary.
CHUNK_BYTES = 4 * 1024 * 1024

#: Media categories by asset kind. X requires the category at INIT and rejects a mismatch, so
#: this is a mapping rather than a guess.
MEDIA_CATEGORY = {"image": "tweet_image", "video": "tweet_video",
                  "document": "tweet_image"}


def upload_media(asset: dict, *, token: str, timeout: int) -> str:
    """Upload one asset through INIT/APPEND/FINALIZE and return its `media_id_string`.

    Raises `ConnectorError` on any failure, which `publish` turns into a refusal of the whole
    post. That is deliberate: the reviewer approved a post *with* this image, so publishing the
    text alone would be publishing something they did not approve.

    A video needs processing after FINALIZE and is polled until X reports `succeeded`. The poll
    honours X's own `check_after_secs` rather than a fixed interval, because a long video asks for
    a longer wait and guessing shorter just burns rate limit.
    """
    spec = media.PLATFORM_SPECS.get("x")
    kind = asset.get("kind") or "image"
    ceiling = 0
    if spec is not None:
        for rendition in spec.renditions.get(kind, ()):
            # `purpose`, matching the CHECK in 014. The primary is the one that publishes; a
            # thumbnail's smaller ceiling must not be mistaken for the limit on the file itself.
            if rendition.purpose == "primary":
                ceiling = rendition.max_bytes or 0
    payload, filename, mime = connectors._fetch_bytes(asset, max_bytes=ceiling, platform="X")

    headers = {"Authorization": f"Bearer {token}"}
    category = MEDIA_CATEGORY.get(kind, "tweet_image")

    init = connectors._json_request(
        UPLOAD_URL, method="POST", platform="X", timeout=timeout,
        data=urllib.parse.urlencode({"command": "INIT", "total_bytes": str(len(payload)),
                                     "media_type": mime,
                                     "media_category": category}).encode(),
        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    media_id = str(init.get("media_id_string") or init.get("media_id") or "")
    if not media_id:
        raise connectors.ConnectorError(
            "X accepted the upload INIT but returned no media id, so this file cannot be "
            "attached.")

    for index, offset in enumerate(range(0, len(payload), CHUNK_BYTES)):
        chunk = payload[offset:offset + CHUNK_BYTES]
        body, content_type = connectors._multipart(
            {"command": "APPEND", "media_id": media_id, "segment_index": str(index)},
            {"media": (filename, chunk, mime)})
        connectors._json_request(
            UPLOAD_URL, method="POST", data=body, platform="X", timeout=timeout,
            headers={**headers, "Content-Type": content_type})

    final = connectors._json_request(
        UPLOAD_URL, method="POST", platform="X", timeout=timeout,
        data=urllib.parse.urlencode({"command": "FINALIZE",
                                     "media_id": media_id}).encode(),
        headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})

    _await_processing(final, media_id, token=token, timeout=timeout)
    return media_id


def _await_processing(final: dict, media_id: str, *, token: str, timeout: int) -> None:
    """Poll STATUS until X reports the upload usable, or raise with its own reason.

    An image comes back from FINALIZE with no `processing_info` and is ready immediately, so the
    common case makes no extra call at all.
    """
    info = final.get("processing_info") or {}
    attempts = 0
    while info.get("state") in ("pending", "in_progress"):
        attempts += 1
        if attempts > _max_processing_polls():
            raise connectors.ConnectorError(
                f"X was still processing this upload after {attempts} checks. The post was not "
                f"sent; try again once the file is shorter or smaller.")
        wait = info.get("check_after_secs")
        time.sleep(max(1, min(int(wait or 5), 30)))
        status = connectors._json_request(
            f"{UPLOAD_URL}?command=STATUS&media_id={urllib.parse.quote(media_id)}",
            platform="X", timeout=timeout,
            headers={"Authorization": f"Bearer {token}"})
        info = status.get("processing_info") or {}

    if info.get("state") == "failed":
        detail = ((info.get("error") or {}).get("message")
                  or (info.get("error") or {}).get("name") or "")
        raise connectors.ConnectorError(
            f"X rejected this upload during processing. {connectors._short(str(detail))}")


def _max_processing_polls() -> int:
    try:
        return max(1, int(connectors._env("X_MEDIA_POLL_ATTEMPTS", "20")))
    except ValueError:
        return 20


def _send(text: str, *, reply_to: str | None, token: str, timeout: int, account: dict,
          media_ids: list[str] | None = None) -> str:
    """Create one post, as a reply when `reply_to` is given. Returns the post id.

    `in_reply_to_tweet_id` under `reply` is what makes the second post a thread rather than a
    standalone post, and it is the whole mechanism: X has no thread object, only posts that
    reply to each other.
    """
    payload: dict = {"text": text}
    if reply_to:
        payload["reply"] = {"in_reply_to_tweet_id": str(reply_to)}
    if media_ids:
        payload["media"] = {"media_ids": [str(m) for m in media_ids]}

    community_id = str(account.get("community_id") or "") or connectors._env("X_COMMUNITY_ID") or next(
        (s.removeprefix("community:") for s in (account.get("scopes") or [])
         if str(s).startswith("community:")), "")
    # Only the head post carries the community: a reply inherits its parent's placement, and
    # sending the field on a reply is how X rejects the whole call.
    if community_id and not reply_to:
        payload["community_id"] = community_id
        if connectors._flag("X_COMMUNITY_SHARE_WITH_FOLLOWERS", False):
            payload["share_with_followers"] = True

    parsed = connectors._json_request(
        f"{API_BASE}/tweets", method="POST", data=json.dumps(payload).encode(),
        platform="X", timeout=timeout,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    post_id = (parsed.get("data") or {}).get("id")
    if not post_id:
        raise connectors.ConnectorError(
            f"X accepted the request but reported no post id, so this post cannot be confirmed. "
            f"{connectors._short(str(parsed.get('errors') or ''))}")
    return str(post_id)


def _url(post_id: str) -> str:
    return f"https://x.com/i/web/status/{post_id}" if post_id else ""


def metrics(target: dict, dest: dict | None = None) -> Metrics:
    """Public metrics for every post in this target, summed across the thread.

    Summed rather than reported per post, and that is a judgement worth stating: a thread is one
    piece of content, and five rows of likes for five replies answers a question nobody asked.
    The per-post ids stay in `social_platform_post_data`, so the breakdown is recoverable.

    `impression_count` is present only on posts from the authenticated account and only on some
    access tiers. Its absence is reported as a missing *metric*, not as a zero -- the others are
    still returned, because partial figures are useful and a pretended zero is not.
    """
    posts = [p["provider_post_id"] for p in posts_of(target["id"]) if p["provider_post_id"]]
    if not posts:
        return Metrics(False, "No X post id is recorded for this destination.")

    try:
        token = connectors._x_token(target.get("org_id"))
        parsed = connectors._json_request(
            f"{API_BASE}/tweets?ids={','.join(posts[:100])}"
            f"&tweet.fields=public_metrics",
            platform="X", timeout=connectors._timeout("X_REQUEST_TIMEOUT_SECONDS", 60),
            headers={"Authorization": f"Bearer {token}"})
    except connectors.ConnectorError as exc:
        return Metrics(False, str(exc))

    rows = parsed.get("data") or []
    if not rows:
        return Metrics(False, ("X returned no data for these post ids. They may have been "
                               "deleted, or the account may no longer have access to them."))

    totals: dict[str, int] = {}
    for row in rows:
        for key, value in (row.get("public_metrics") or {}).items():
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
    if not totals:
        return Metrics(False, ("X returned the posts but no public metrics, which usually means "
                               "the access tier does not include them."))
    totals["posts_measured"] = len(rows)
    return Metrics(True, values=totals)


PROVIDER = Provider(
    key="x",
    label="X",
    publish=publish,
    verify=verify,
    readiness=readiness,
    metrics=metrics,
    modes=("api",),
    # One account publishes as itself. There is nowhere else for an X post to go, so a second
    # destination on one account would be two names for one place.
    # True since X Communities became destinations: one account posts to its own timeline and
    # to each community it belongs to, each a separate place with its own rules.
    many_destinations=True,
)
