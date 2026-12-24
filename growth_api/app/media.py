"""Media library: upload, probe, and plan the per-platform renditions.

This is the foundation of "upload once, publish everywhere". One original goes in; the planner
decides what each selected destination needs and records a `media_variants` row per
(platform, purpose); the build jobs produce the files.

The design decision that matters most here is **what the planner does when a destination is
impossible.** An eleven-minute source cannot become a 90-second Reel, and there are three ways
to handle that:

1. Truncate it silently. The reviewer then approves a Reel that is the first 90 seconds of
   something, having been shown a thumbnail. This is the option that produces a published post
   nobody intended, so it is not offered.
2. Fail the variant. `failed` means "retry might work", and the publishing dashboard offers a
   retry button for it. Retrying will never make the source shorter.
3. Record it as `skipped` with the platform's own rule in words.

The planner does (3). `skipped` plus a `note` is the honest answer, it renders as an explanation
rather than a red cross, and `PLATFORM_SPECS` carries a `trim_allowed` flag so a destination
where truncation *is* the normal editorial choice can opt into it explicitly, per platform,
rather than by accident.

**On the numbers in `PLATFORM_SPECS`.** They are configuration, not facts this module knows.
Every platform changes its limits, several have changed them while this was being written, and a
limit copied into code is wrong the moment it changes. So each entry cites what it is and the
planner reads the table rather than hard-coding a comparison. Verify them against the platform's
current documentation before trusting a refusal, and treat a surprising refusal as a sign the
table is stale rather than the source being wrong.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from . import jobs, notify, storage, video
from .auth import audit
from .common import require_editor, require_viewer
from .db import one, q, tone, tq, tx
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["media"])
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")

#: How many files one upload request may carry. Bounds the request, and bounds the number of
#: ffprobe jobs a single click can queue.
MAX_FILES_PER_UPLOAD = int(os.getenv("MEDIA_MAX_FILES_PER_UPLOAD", "20"))


@dataclass(frozen=True, slots=True)
class Rendition:
    """One output a platform needs from one source.

    `purpose` matches the CHECK in `014_media_video.sql`. A platform usually needs a `primary`
    and often a `thumbnail`; `media_variants` is keyed on (asset, platform, purpose), so these
    are what make two renditions for one platform distinct rather than conflicting.
    """

    purpose: str
    #: Target geometry as (width, height), or None to keep the source's.
    size: tuple[int, int] | None = None
    #: Accepted aspect ratios as (w, h). Empty means the platform does not constrain it.
    aspects: tuple[tuple[int, int], ...] = ()
    max_seconds: float | None = None
    max_bytes: int | None = None
    container: str = "mp4"
    #: Whether cutting the source down to `max_seconds` is an acceptable editorial act for this
    #: destination, or a misrepresentation. False means an over-long source is skipped with a
    #: reason instead of being quietly trimmed.
    trim_allowed: bool = False
    note: str = ""


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    """What one destination accepts. Read by the planner; never hard-coded into a comparison."""

    key: str
    label: str
    #: Source kinds this platform can take at all.
    accepts: tuple[str, ...]
    renditions: dict[str, tuple[Rendition, ...]] = field(default_factory=dict)
    #: Longest text the platform accepts for the post body, for the metadata editor. None means
    #: no practical limit.
    text_limit: int | None = None
    #: Whether the official API supports creating a draft the platform itself stores. Where it
    #: does not, Growth OS holds an internal draft and must say so rather than implying the
    #: platform has one -- requirement 4.6 is explicit about not misrepresenting this.
    native_draft: bool = False
    #: One line on what the API will and will not do, shown in the UI next to the destination.
    api_note: str = ""


#: Common video rendition shapes, named so the table below reads as intent rather than numbers.
_LANDSCAPE_1080 = (1920, 1080)
_VERTICAL_1080 = (1080, 1920)
_SQUARE_1080 = (1080, 1080)

#: Platform limits. **Configuration, not facts.** See the module docstring: verify against
#: current platform documentation, and treat a surprising refusal as a stale entry here.
#:
#: Sizes in bytes are written as arithmetic so the unit is visible at a glance and a typo in the
#: number of zeros is hard to make.
PLATFORM_SPECS: dict[str, PlatformSpec] = {
    "youtube": PlatformSpec(
        key="youtube", label="YouTube", accepts=("video",),
        text_limit=5000,  # description
        native_draft=True,
        api_note=("Data API v3 resumable upload, long-form and Shorts (a vertical cut of three "
                  "minutes or less). Privacy comes from YOUTUBE_PRIVACY or the target options; a "
                  "Google Cloud project that has not passed YouTube's API audit can only upload "
                  "private videos. An upload costs 1600 of a 10000 default daily quota, so "
                  "roughly six a day."),
        renditions={
            "video": (
                Rendition("primary", size=_LANDSCAPE_1080, aspects=((16, 9),),
                          max_bytes=128 * 1024 * 1024 * 1024,
                          note="16:9 1080p H.264/AAC. The long-form cut."),
                Rendition("thumbnail", size=(1280, 720), aspects=((16, 9),),
                          max_bytes=2 * 1024 * 1024, container="jpg",
                          note="A frame for a reviewer to accept or replace."),
                Rendition("caption", container="srt",
                          note="Subtitle track, uploaded separately from the video."),
            ),
        }),
    "bluesky": PlatformSpec(
        key="bluesky", label="Bluesky", accepts=("image",),
        text_limit=300,
        native_draft=False,
        api_note=("AT Protocol with an app password (never the account password). Links are made "
                  "clickable with facets. One image up to 1 MB per post; no video here. Replies "
                  "carry no per-post cost."),
        renditions={
            "image": (
                Rendition("primary", max_bytes=1_000_000, container="jpg",
                          note="Bluesky's blob ceiling is 1 MB."),
            ),
        }),
    "mastodon": PlatformSpec(
        key="mastodon", label="Mastodon", accepts=("image", "video"),
        text_limit=500,  # the default; an instance may raise it and verify records the real one
        native_draft=False,
        api_note=("Mastodon API on the destination's own instance. Posts are idempotent per "
                  "target, so a retry cannot double-post. The character limit is per instance."),
        renditions={
            "image": (Rendition("primary", max_bytes=16 * 1024 * 1024, container="jpg"),),
            "video": (Rendition("primary", max_bytes=16 * 1024 * 1024,
                                note="Instance upload limits vary; 16 MB is a safe floor."),),
        }),
    "linkedin": PlatformSpec(
        key="linkedin", label="LinkedIn", accepts=("image", "video"),
        text_limit=3000,
        native_draft=False,
        api_note=("Images, carousels and video through Postiz. The direct LinkedIn route "
                  "(member or organisation token) is text only and refuses a target carrying "
                  "media rather than publishing it without it."),
        renditions={
            "image": (Rendition("primary", max_bytes=8 * 1024 * 1024, container="jpg"),),
            "video": (Rendition("primary", max_bytes=500 * 1024 * 1024),),
        }),
    "devto": PlatformSpec(
        key="devto", label="Dev.to", accepts=(),
        text_limit=None,
        native_draft=False,
        api_note=("Forem API with a per-user API key. Markdown article with a required title; "
                  "tags, canonical_url and draft come from the target options. options.draft "
                  "stages an unpublished draft on Dev.to itself."),
        renditions={}),
    "blog": PlatformSpec(
        key="blog", label="VyomQuant blog", accepts=(),
        text_limit=30_000,
        native_draft=False,
        api_note=("Published on www.vyomquant.in/blog. The website collects the approved article, "
                  "checks it again and adds the page itself; nothing is sent from here."),
        renditions={}),
    "whatsapp": PlatformSpec(
        key="whatsapp", label="WhatsApp Channel", accepts=("image", "video"),
        text_limit=4096,
        native_draft=False,
        api_note=("Manual: WhatsApp Channels have no publishing API, and automating WhatsApp Web "
                  "breaches its terms. Approved content is posted by a person from the manual "
                  "export."),
        renditions={
            "image": (Rendition("primary", max_bytes=5 * 1024 * 1024, container="jpg"),),
            "video": (Rendition("primary", max_bytes=16 * 1024 * 1024,
                                note="WhatsApp's 16 MB media ceiling."),),
        }),
    "tradingview": PlatformSpec(
        key="tradingview", label="TradingView Idea", accepts=("image",),
        text_limit=10000,
        native_draft=False,
        api_note=("Manual: TradingView has no public API for publishing Ideas, and automated "
                  "posting breaches its house rules. Ideas are posted by a person from the "
                  "manual export with a chart attached."),
        renditions={
            "image": (Rendition("primary", max_bytes=10 * 1024 * 1024, container="png"),),
        }),
    "instagram": PlatformSpec(
        key="instagram", label="Instagram", accepts=("video", "image"),
        text_limit=2200,  # caption
        native_draft=False,
        api_note=("Content Publishing API needs an Instagram professional (Business or Creator) "
                  "account. A linked Facebook Page is no longer required -- Instagram API with "
                  "Unified Login authenticates against Instagram directly -- and App Review is "
                  "needed only to publish for accounts other than your own, which a tester role "
                  "covers. Media is fetched by Meta from a public URL rather than uploaded, and "
                  "a caption belongs to a media object, so there is no text-only post. No draft "
                  "endpoint, so a pre-publication item is an internal Growth OS draft."),
        renditions={
            "video": (
                # Reels are a different product from a feed video, not a resize of one, which is
                # why trimming is refused rather than defaulted: a 10-minute explainer cut to its
                # first 90 seconds is not the same content.
                Rendition("primary", size=_VERTICAL_1080, aspects=((9, 16),),
                          max_seconds=90, max_bytes=100 * 1024 * 1024, trim_allowed=False,
                          note="Reel, 9:16. A source longer than the cap is reported, not cut."),
                Rendition("cover", size=_VERTICAL_1080, container="jpg",
                          max_bytes=8 * 1024 * 1024, note="Cover frame."),
            ),
            "image": (
                Rendition("primary", size=_SQUARE_1080, aspects=((1, 1), (4, 5), (191, 100)),
                          max_bytes=8 * 1024 * 1024, container="jpg",
                          note="Feed image. 1:1, 4:5 or 1.91:1."),
            ),
        }),
    "facebook": PlatformSpec(
        key="facebook", label="Facebook Page", accepts=("image", "video"),
        text_limit=63206,  # message
        native_draft=False,
        api_note=("Pages API. A text post is one call and publishes immediately; an image is "
                  "fetched by Meta from a public URL rather than uploaded. Video needs Meta's "
                  "resumable upload session, which is not implemented, so a video target is "
                  "refused by name rather than failing obscurely. Needs a Page access token "
                  "derived from a long-lived user token -- an Explorer token lasts about an "
                  "hour."),
        renditions={
            "image": (
                Rendition("primary", max_bytes=8 * 1024 * 1024, container="jpg",
                          note="Page photo post."),
            ),
            # Through Postiz; the direct Pages route refuses video by name.
            "video": (Rendition("primary", max_bytes=1024 * 1024 * 1024),),
        }),
    "threads": PlatformSpec(
        key="threads", label="Threads", accepts=("video", "image"),
        # 500 is Threads' own ceiling. `llm.PLATFORM_SPECS` asks Grok for under 450, which is a
        # drafting target with headroom rather than a second opinion about the limit.
        text_limit=500,
        native_draft=False,
        api_note=("Own host (graph.threads.net) on its own v1.0 track, not the Graph version. "
                  "Publishes in two calls -- create a container, then publish it -- and text "
                  "alone is a valid post. Media is fetched by Meta from a public URL. App Review "
                  "is needed only to post for accounts other than your own; a tester role covers "
                  "your own. 250 API-published posts per rolling 24 hours per profile."),
        renditions={
            "video": (
                Rendition("primary", size=_VERTICAL_1080, aspects=((9, 16), (1, 1)),
                          max_seconds=300, max_bytes=1024 * 1024 * 1024, trim_allowed=False,
                          note="Threads video."),
            ),
            "image": (
                Rendition("primary", max_bytes=8 * 1024 * 1024, container="jpg",
                          note="Threads image."),
            ),
        }),
    "tiktok": PlatformSpec(
        key="tiktok", label="TikTok", accepts=("video", "image"),
        text_limit=2200,  # caption
        native_draft=False,
        api_note=("TikTok Content Posting API, direct post. Video is uploaded in chunks; photos "
                  "are pulled from this app's verified domain. Until TikTok audits the app, "
                  "posts are visible to the account owner only."),
        renditions={
            "video": (
                Rendition("primary", size=_VERTICAL_1080, aspects=((9, 16),),
                          max_seconds=600, max_bytes=1024 * 1024 * 1024, trim_allowed=False,
                          note="9:16 vertical video."),
            ),
            "image": (
                Rendition("primary", size=_VERTICAL_1080, max_bytes=20 * 1024 * 1024,
                          container="jpg", note="Photo post, 9:16 works best."),
            ),
        }),
    "pinterest": PlatformSpec(
        key="pinterest", label="Pinterest", accepts=("image", "video"),
        text_limit=500,  # pin description
        native_draft=False,
        api_note=("Pinterest API v5: a pin on a board, image (sent inline) or video (Pinterest's "
                  "media upload). Every pin needs an image or a video."),
        renditions={
            "image": (
                Rendition("primary", size=(1000, 1500), aspects=((2, 3),),
                          max_bytes=20 * 1024 * 1024, container="jpg", note="2:3 pin."),
            ),
            "video": (
                Rendition("primary", size=_VERTICAL_1080, aspects=((9, 16), (2, 3)),
                          max_seconds=900, max_bytes=2 * 1024 * 1024 * 1024,
                          trim_allowed=False, note="Video pin."),
            ),
        }),
    "x": PlatformSpec(
        key="x", label="X", accepts=("video", "image"),
        text_limit=280,
        native_draft=False,
        api_note=("Media upload plus a post, on a paid API tier. There is no draft endpoint, so "
                  "a pre-publication item is an internal Growth OS draft."),
        renditions={
            "video": (
                Rendition("primary", size=_LANDSCAPE_1080, aspects=((16, 9), (1, 1)),
                          max_seconds=140, max_bytes=512 * 1024 * 1024, trim_allowed=False,
                          note="Up to 2 minutes 20 seconds on a standard account."),
            ),
            "image": (
                Rendition("primary", max_bytes=5 * 1024 * 1024, container="jpg",
                          note="Up to 5 MB."),
            ),
        }),
    "reddit": PlatformSpec(
        key="reddit", label="Reddit", accepts=("video", "image"),
        text_limit=40000,  # selftext
        native_draft=False,
        api_note=("Submit endpoint posts directly to a subreddit; there is no draft endpoint on "
                  "the public API, so a pre-publication item is an internal Growth OS draft. "
                  "Each subreddit's own rules apply and the API will not tell you in advance."),
        renditions={
            "video": (
                Rendition("primary", size=_LANDSCAPE_1080,
                          max_seconds=15 * 60, max_bytes=1024 * 1024 * 1024,
                          note="Native video upload."),
            ),
            "image": (
                Rendition("primary", max_bytes=20 * 1024 * 1024, container="jpg"),
            ),
        }),
    "discord": PlatformSpec(
        key="discord", label="Discord channel", accepts=("video", "image", "document"),
        text_limit=2000,  # message content
        native_draft=False,
        api_note=("Incoming webhook or an authorised bot, both over REST -- no gateway process "
                  "and no privileged intents. A webhook posts to exactly one channel, which is "
                  "what makes it the safer credential. The 8 MB attachment ceiling is the "
                  "unboosted default and rises with the server's boost tier, so "
                  "DISCORD_MAX_UPLOAD_BYTES moves it rather than an edit here."),
        renditions={
            "video": (
                Rendition("primary", size=_LANDSCAPE_1080,
                          max_bytes=8 * 1024 * 1024,
                          note="Compressed to fit the unboosted attachment ceiling."),
            ),
            "image": (
                Rendition("primary", max_bytes=8 * 1024 * 1024, container="jpg"),
            ),
            "document": (
                Rendition("primary", max_bytes=8 * 1024 * 1024, container="",
                          note="Sent as an attachment, unaltered."),
            ),
        }),
    "telegram": PlatformSpec(
        key="telegram", label="Telegram channel", accepts=("video", "image", "document"),
        text_limit=1024,  # caption on a media message
        native_draft=False,
        api_note=("Bot API sendVideo. The bot must be an administrator of the channel. The "
                  "hosted Bot API caps an upload at 50 MB; a self-hosted Bot API server raises "
                  "that, which is why the planner reports the cap rather than assuming it."),
        renditions={
            "video": (
                Rendition("primary", size=_LANDSCAPE_1080,
                          max_bytes=50 * 1024 * 1024,
                          note="Compressed to fit the Bot API upload cap."),
            ),
            "image": (
                Rendition("primary", max_bytes=10 * 1024 * 1024, container="jpg"),
            ),
            "document": (
                Rendition("primary", max_bytes=50 * 1024 * 1024, container="",
                          note="Sent as a document, unaltered."),
            ),
        }),
}


def _postiz_spec(key: str, label: str, accepts: tuple[str, ...], text_limit: int | None,
                 note: str) -> PlatformSpec:
    """A platform reached only through the Postiz relay. Postiz uploads the original file and
    the platform sizes it, so one generous rendition per kind is enough."""
    renditions = {}
    if "image" in accepts:
        renditions["image"] = (Rendition("primary", max_bytes=10 * 1024 * 1024, container="jpg"),)
    if "video" in accepts:
        renditions["video"] = (Rendition("primary", max_bytes=500 * 1024 * 1024),)
    return PlatformSpec(key=key, label=label, accepts=accepts, text_limit=text_limit,
                        native_draft=False, api_note="Through Postiz. " + note,
                        renditions=renditions)


#: Platforms this application publishes to only through Postiz (see social/postiz.py).
PLATFORM_SPECS.update({
    "gmb": _postiz_spec("gmb", "Google Business Profile", ("image",), 1500,
                        "A local post on the business profile; one image."),
    "medium": _postiz_spec("medium", "Medium", (), None, "A markdown article with a title."),
    "hashnode": _postiz_spec("hashnode", "Hashnode", (), None, "A markdown article."),
    "wordpress": _postiz_spec("wordpress", "WordPress", ("image",), None,
                              "A blog post on the connected WordPress site."),
    "lemmy": _postiz_spec("lemmy", "Lemmy", ("image",), 10000,
                          "A post in a chosen Lemmy community; somebody else's community, so "
                          "promotion needs a recorded yes."),
    "farcaster": _postiz_spec("farcaster", "Farcaster", ("image",), 1024,
                              "A cast, optionally into a channel."),
    "nostr": _postiz_spec("nostr", "Nostr", ("image",), None, "A note."),
    "vk": _postiz_spec("vk", "VK", ("image", "video"), 15000, "A wall post."),
    "slack": _postiz_spec("slack", "Slack", ("image",), 40000, "A message in a chosen channel."),
    "tumblr": _postiz_spec("tumblr", "Tumblr", ("image", "video"), None, "A post."),
    "mewe": _postiz_spec("mewe", "MeWe", ("image", "video"), 63000,
                         "A timeline post or a post in a chosen group."),
    "skool": _postiz_spec("skool", "Skool", ("image",), 10000,
                          "A post in a chosen Skool group, with a title."),
    "whop": _postiz_spec("whop", "Whop", ("image",), 10000, "A post in a chosen Whop forum."),
    "kick": _postiz_spec("kick", "Kick", (), 500, "A chat message on the channel."),
    "twitch": _postiz_spec("twitch", "Twitch", (), 500, "A chat message on the channel."),
    "dribbble": _postiz_spec("dribbble", "Dribbble", ("image",), 1000,
                             "A shot: needs an image."),
    "moltbook": _postiz_spec("moltbook", "Moltbook", (), 2000, "A post."),
})

PLATFORMS: tuple[str, ...] = tuple(PLATFORM_SPECS)


# ---------------- planning ----------------

@dataclass(frozen=True, slots=True)
class PlannedVariant:
    """One planner decision, before it becomes a row. `status` is 'planned' or 'skipped'."""

    platform: str
    purpose: str
    status: str
    note: str
    spec: dict


def plan_for_asset(asset, platforms) -> list[PlannedVariant]:
    """Decide what each selected platform needs from this asset. Pure: no database writes.

    Separated from `plan_variants` so the decisions are testable without a database, which
    matters because this is where every "can this be published there" judgement lives.

    An unprobed asset plans nothing. Duration and dimensions decide what is possible, and
    guessing them from the file name would produce a plan that the build stage then contradicts.
    """
    decisions: list[PlannedVariant] = []
    for platform in platforms:
        spec = PLATFORM_SPECS.get(platform)
        if spec is None:
            continue
        if asset["kind"] not in spec.accepts:
            decisions.append(PlannedVariant(
                platform, "primary", "skipped",
                f"{spec.label} does not accept {asset['kind']} content through its API. "
                f"It accepts: {', '.join(spec.accepts) or 'text only'}.", {}))
            continue
        for rendition in spec.renditions.get(asset["kind"], ()):
            decisions.append(_decide(asset, spec, rendition))
    return decisions


def _decide(asset, spec: PlatformSpec, rendition: Rendition) -> PlannedVariant:
    """One rendition's planner decision, with the platform's rule quoted when it refuses."""
    plan = {
        "size": list(rendition.size) if rendition.size else None,
        "container": rendition.container,
        "max_bytes": rendition.max_bytes,
        "max_seconds": rendition.max_seconds,
        "source_note": rendition.note,
    }

    # A derived artefact -- a thumbnail, a cover frame, a caption file -- has no duration to
    # check against, so the duration gate does not apply to it.
    derived = rendition.purpose in ("thumbnail", "cover", "caption")
    duration = float(asset["duration_s"] or 0)

    if not derived and rendition.max_seconds and duration > rendition.max_seconds:
        if not rendition.trim_allowed:
            return PlannedVariant(
                spec.key, rendition.purpose, "skipped",
                f"This source runs {_mmss(duration)} and {spec.label} caps this format at "
                f"{_mmss(rendition.max_seconds)}. Cutting it down is an editorial decision, so "
                f"it is not done automatically: upload a short cut, or use the video pipeline's "
                f"vertical cut, which is written as its own piece rather than truncated.", plan)
        plan["trim_to_seconds"] = rendition.max_seconds

    if rendition.purpose == "caption" and not derived:
        pass  # unreachable; kept so the derived set and this branch cannot silently disagree

    return PlannedVariant(spec.key, rendition.purpose, "planned", rendition.note, plan)


def _mmss(seconds: float) -> str:
    seconds = int(round(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def plan_variants(asset_id: int, org_id: int, platforms) -> dict:
    """Persist the plan and queue a build job per buildable rendition.

    `ON CONFLICT (asset_id, platform, purpose) DO UPDATE` rather than `DO NOTHING`: re-planning
    after a platform limit changes, or after the asset was re-probed, should update a stale
    decision. The guard is on `status` -- a variant already `ready` is left alone, because
    rebuilding a finished rendition would invalidate a post that already references it.
    """
    asset = one("SELECT * FROM media_assets WHERE id = %s AND org_id = %s", (asset_id, org_id))
    if asset is None:
        raise HTTPException(404, "No such media asset.")
    if asset["probe"] is None:
        raise HTTPException(409, "This asset has not been inspected yet. Its duration and "
                                 "dimensions decide what each platform can take, so planning "
                                 "waits for that. Try again in a moment.")
    wanted = [p for p in dict.fromkeys(platforms) if p in PLATFORM_SPECS]
    if not wanted:
        raise HTTPException(400, "Choose at least one destination.")

    planned, skipped = 0, 0
    with tx() as c:
        for decision in plan_for_asset(asset, wanted):
            row = tone(c, """INSERT INTO media_variants (org_id, asset_id, platform, purpose,
                                                          status, spec, note)
                             VALUES (%s,%s,%s,%s,%s,%s,%s)
                             ON CONFLICT (asset_id, platform, purpose) DO UPDATE
                               SET status = EXCLUDED.status, spec = EXCLUDED.spec,
                                   note = EXCLUDED.note
                               WHERE media_variants.status <> 'ready'
                             RETURNING id, status""",
                       (org_id, asset_id, decision.platform, decision.purpose, decision.status,
                        json.dumps(decision.spec), decision.note))
            if row is None:
                continue  # already ready; left alone on purpose
            if row["status"] == "planned":
                planned += 1
            else:
                skipped += 1

    # Queued outside the transaction: `jobs.enqueue` opens its own connection, and enqueueing
    # inside would mean a rollback leaves jobs pointing at variants that do not exist.
    for row in q("""SELECT id FROM media_variants
                     WHERE asset_id = %s AND org_id = %s AND status = 'planned'""",
                 (asset_id, org_id)):
        jobs.enqueue("media_build_variant", {"variant_id": row["id"]}, org_id=org_id,
                     idempotency_key=f"media_variant:{row['id']}", max_attempts=3)

    audit("media_variants_planned", f"asset #{asset_id}",
          f"{planned} planned, {skipped} skipped across {len(wanted)} destinations")
    return {"asset_id": asset_id, "planned": planned, "skipped": skipped}


# ---------------- upload ----------------

def store_upload(upload: UploadFile, *, org_id: int, uploader_id: int,
                 origin: str = "upload") -> dict:
    """Store one uploaded file as a `media_assets` row and queue its probe.

    The row is written before the probe runs, and `probe IS NULL` is what marks it uninspected.
    Probing inline would mean a 400 MB upload waits on ffprobe inside the request, and would
    make the route fail on the web host, where ffmpeg is deliberately absent.
    """
    stored = storage.save_stream(upload.file, org_id=org_id, kind="media",
                                 filename=upload.filename or "upload")
    kind = _kind_of(stored.mime)
    # `provider` is stamped here rather than left to the column default, because the library's
    # provenance filter reads it and a NULL is invisible to every value of that filter. An asset
    # a person chose and uploaded has a provider -- the person -- and `upload` is the name this
    # module's own `PROVIDERS` tuple gives it. Leaving it NULL meant "Uploaded" matched nothing,
    # which is the worst kind of filter: one that returns an empty list rather than an error.
    asset = one("""INSERT INTO media_assets (org_id, kind, origin, provider, filename, mime,
                                             bytes, sha256, storage_key, uploaded_by)
                   VALUES (%s,%s,%s,'upload',%s,%s,%s,%s,%s,%s) RETURNING *""",
                (org_id, kind, origin, stored.filename, stored.mime, stored.bytes,
                 stored.sha256, stored.key, uploader_id))
    jobs.enqueue("media_probe", {"asset_id": asset["id"]}, org_id=org_id,
                 idempotency_key=f"media_probe:{asset['id']}", max_attempts=3)
    audit("media_uploaded", f"asset #{asset['id']}",
          f"{stored.filename} ({stored.mime}, {stored.bytes} bytes)")
    return asset


def _kind_of(mime: str) -> str:
    """The `media_assets.kind` for a stored MIME type.

    Derived from the type we decided to store it as, not from the upload's claim: `check_type`
    has already reconciled the extension with the file's signature, so this is reading our own
    conclusion.
    """
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime in ("application/x-subrip", "text/vtt"):
        return "subtitle"
    return "document"


def duplicate_of(org_id: int, sha256: str, exclude_id: int | None = None):
    """An existing asset with the same bytes in this organisation, if there is one.

    Reported, never enforced. The same file legitimately backs two campaigns, so a uniqueness
    constraint would be wrong; what is useful is telling the uploader that this is the file they
    already uploaded in March, so they can reuse its variants instead of rebuilding them.
    """
    # The casts are not decoration. Without them, calling this with the documented
    # `exclude_id=None` default sends an untyped NULL into `%s IS NULL`, and PostgreSQL answers
    # *"could not determine data type of parameter"* rather than running the query -- so the
    # default argument was unusable and only callers that passed an id worked. Annotating the
    # placeholder makes the None path do what the signature says it does.
    return one("""SELECT id, filename, created_at FROM media_assets
                   WHERE org_id = %s AND sha256 = %s
                     AND (%s::bigint IS NULL OR id <> %s::bigint)
                   ORDER BY id LIMIT 1""", (org_id, sha256, exclude_id, exclude_id))


# ---------------- job handlers ----------------

@jobs.handler("media_probe")
def probe_asset_job(job: dict) -> dict:
    """Fill an asset's technical columns with what ffprobe reports.

    Runs on the worker: ffprobe is absent from the API image by design. A clear failure here is
    better than a guess, because every planner decision downstream rests on these numbers.
    """
    asset_id = int(job["payload"]["asset_id"])
    asset = one("SELECT * FROM media_assets WHERE id = %s", (asset_id,))
    if asset is None:
        return {"skipped": "asset no longer exists"}
    if asset["probe"] is not None:
        return {"skipped": "already probed"}
    ok, why = video.ffmpeg_available()
    if not ok:
        raise RuntimeError(why)

    with tempfile.TemporaryDirectory() as tmp:
        local = storage.fetch_to(asset["storage_key"], Path(tmp) / asset["filename"])
        probe = video.probe_media(local)
    q("""UPDATE media_assets SET width = %s, height = %s, duration_s = %s, video_codec = %s,
                                 audio_codec = %s, probe = %s
          WHERE id = %s""",
      (probe.get("width"), probe.get("height"), probe.get("duration_s"),
       probe.get("video_codec"), probe.get("audio_codec"),
       json.dumps(probe.get("raw") or {}), asset_id))
    if asset["uploaded_by"]:
        notify.notify([asset["uploaded_by"]], category="content", kind="media_probed",
                      title=f"Ready to publish: {asset['filename'][:70]}",
                      body="Inspection finished, so destinations can be chosen.",
                      link=f"/admin/media/{asset_id}", entity_type="media_asset",
                      entity_id=asset_id, dedupe_key=f"media:{asset_id}:probed",
                      org_id=asset["org_id"])
    return {"asset_id": asset_id, "duration_s": probe.get("duration_s"),
            "size": [probe.get("width"), probe.get("height")]}


@jobs.handler("media_build_variant")
def build_variant_job(job: dict) -> dict:
    """Produce one rendition with FFmpeg.

    The variant's `spec` is the recipe, read from the row rather than recomputed, so a rebuild
    produces the same output as the original build even if `PLATFORM_SPECS` has changed since.
    That is the whole reason `spec` is stored.
    """
    variant_id = int(job["payload"]["variant_id"])
    variant = one("""SELECT v.*, a.storage_key AS source_key, a.filename AS source_name,
                            a.kind AS source_kind, a.duration_s AS source_duration
                       FROM media_variants v JOIN media_assets a ON a.id = v.asset_id
                      WHERE v.id = %s""", (variant_id,))
    if variant is None:
        return {"skipped": "variant no longer exists"}
    if variant["status"] == "ready":
        return {"skipped": "already built"}
    if variant["status"] == "skipped":
        return {"skipped": "the planner ruled this destination out"}

    ok, why = video.ffmpeg_available()
    if not ok:
        # The status stays 'planned', because nothing was attempted: an absent FFmpeg is a fact
        # about this host, not about this rendition, and the job's own retry will succeed once it
        # lands on the worker. What would be wrong is silence -- the asset page would show
        # 'planned' indefinitely with no hint why -- so the reason goes in `note` while the
        # status keeps telling the truth.
        q("UPDATE media_variants SET note = %s WHERE id = %s", (why[:1000], variant_id))
        raise RuntimeError(why)

    q("UPDATE media_variants SET status = 'processing' WHERE id = %s", (variant_id,))
    spec = variant["spec"] or {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            source = storage.fetch_to(variant["source_key"], tmpdir / variant["source_name"])
            produced = _render_variant(variant, spec, source, tmpdir)
            stored = storage.save_path(
                produced, org_id=variant["org_id"], kind="variant",
                filename=f"{Path(variant['source_name']).stem}-{variant['platform']}"
                         f"-{variant['purpose']}{produced.suffix}")
            probe = video.probe_media(produced) if produced.suffix in (".mp4", ".mov") else {}
        q("""UPDATE media_variants SET status = 'ready', storage_key = %s, mime = %s, bytes = %s,
                                       width = %s, height = %s, duration_s = %s,
                                       completed_at = now(), note = %s
              WHERE id = %s""",
          (stored.key, stored.mime, stored.bytes, probe.get("width"), probe.get("height"),
           probe.get("duration_s"), variant["note"] or "", variant_id))
    except Exception as exc:
        # 'failed' and the reason, so the publishing dashboard can offer a retry that might
        # actually work. A planner refusal is 'skipped' and never reaches here.
        q("UPDATE media_variants SET status = 'failed', note = %s WHERE id = %s",
          (f"{type(exc).__name__}: {exc}"[:1000], variant_id))
        raise

    # Over the platform's cap even after encoding. Recorded as a failure with the measured size,
    # because a variant that cannot be uploaded is not ready however well it encoded.
    cap = spec.get("max_bytes")
    if cap and stored.bytes > int(cap):
        q("""UPDATE media_variants SET status = 'failed', note = %s WHERE id = %s""",
          (f"Encoded to {stored.bytes // (1024 * 1024)} MB, over this platform's "
           f"{int(cap) // (1024 * 1024)} MB cap. Shorten the source or lower the bitrate.",
           variant_id))
        return {"variant_id": variant_id, "over_cap": True, "bytes": stored.bytes}
    return {"variant_id": variant_id, "bytes": stored.bytes}


def _render_variant(variant, spec: dict, source: Path, tmpdir: Path) -> Path:
    """Run the one FFmpeg invocation this rendition needs. Returns the produced file."""
    purpose, container = variant["purpose"], spec.get("container") or "mp4"
    size = spec.get("size")
    out = tmpdir / f"out.{container or 'bin'}"

    if purpose in ("thumbnail", "cover"):
        # A frame from a little way in: frame zero is often a fade from black, which makes a
        # thumbnail that looks like a broken file.
        at = min(3.0, float(variant["source_duration"] or 3) / 2)
        args = ["-ss", f"{at:.2f}", "-i", str(source), "-frames:v", "1"]
        if size:
            args += ["-vf", f"scale={size[0]}:{size[1]}:force_original_aspect_ratio=increase,"
                            f"crop={size[0]}:{size[1]}"]
        video._run_ffmpeg([*args, "-q:v", "3", str(out)], timeout=300)
        return out

    if purpose == "caption":
        # Captions are not transcoded. A subtitle track belongs to the source, and the video
        # pipeline writes one; copying it here keeps the per-platform variant set complete
        # without inventing a second source of truth for the text.
        existing = one("""SELECT storage_key, filename FROM media_assets
                           WHERE org_id = %s AND kind = 'subtitle' AND sha256 <> ''
                           ORDER BY id DESC LIMIT 1""", (variant["org_id"],))
        if existing is None:
            raise RuntimeError("No subtitle track is available for this asset. The video "
                               "pipeline writes one; an uploaded video has none until a "
                               "caption file is uploaded alongside it.")
        return storage.fetch_to(existing["storage_key"], tmpdir / existing["filename"])

    if variant["source_kind"] == "image":
        args = ["-i", str(source)]
        if size:
            args += ["-vf", f"scale={size[0]}:{size[1]}:force_original_aspect_ratio=increase,"
                            f"crop={size[0]}:{size[1]}"]
        video._run_ffmpeg([*args, "-q:v", "3", str(out)], timeout=600)
        return out

    if variant["source_kind"] == "document":
        # Nothing to transcode: the destination takes the file as it is. Copied rather than
        # re-encoded so the bytes a reviewer approved are the bytes that get sent.
        import shutil

        target = tmpdir / f"passthrough{source.suffix}"
        shutil.copy2(source, target)
        return target

    # Video. Scale-and-crop to cover the target frame, which is what makes a landscape source
    # usable as 9:16 without letterboxing, then re-encode to H.264/AAC with faststart so the
    # platform can begin playback before the whole file arrives.
    args = ["-i", str(source)]
    if spec.get("trim_to_seconds"):
        args += ["-t", f"{float(spec['trim_to_seconds']):.3f}"]
    filters = []
    if size:
        filters.append(f"scale={size[0]}:{size[1]}:force_original_aspect_ratio=increase")
        filters.append(f"crop={size[0]}:{size[1]}")
        filters.append("setsar=1")
    if filters:
        args += ["-vf", ",".join(filters)]
    video._run_ffmpeg([*args, "-c:v", "libx264", "-preset", "medium", "-crf", "21",
                       "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                       "-movflags", "+faststart", str(out)], timeout=7200)
    return out


# ---------------- reads ----------------

#: Provenance values `media_assets.provider` may hold, matching the CHECK constraint added in
#: `019_creative_production.sql`. `origin` answers upload-or-generated; this answers which of
#: several generators, which is the question the creative library filters ask. Kept here rather
#: than in `creative.py` because `list_assets` is the only reader that has to validate it, and a
#: filter value that is not in this tuple is ignored rather than passed to the database.
PROVIDERS: tuple[str, ...] = ("upload", "obs", "veo", "vizard", "adobe_express", "pexels",
                              "render", "tts", "localclip")

#: Label per provider for the library's filter control.
PROVIDER_LABELS: dict[str, str] = {
    "upload": "Uploaded", "obs": "OBS recording", "veo": "Veo footage",
    "vizard": "Vizard clip", "adobe_express": "Adobe Express graphic",
    "pexels": "Pexels footage", "render": "FFmpeg render", "tts": "Voiceover",
    # Distinguished from "Vizard clip" on purpose: both are clips of a longer recording, and
    # only one of them cost provider minutes. Collapsing them would make the library unable to
    # answer "what did we pay to produce", which is the question provenance exists for.
    "localclip": "Local clip (free)",
}


#: Item statuses that mean an asset has been cleared for publication. `publishing` and
#: `complete` count because both are downstream of an approval that happened: an asset whose
#: post has already gone out is certainly approved.
APPROVED_ITEM_STATUSES: tuple[str, ...] = ("approved", "scheduled", "publishing", "complete")

#: The approval subquery, built once from the tuple above and used by both the filter and the
#: SELECT. One definition because the alternative is two copies of a status list: the filter
#: would then be able to disagree with the column it filters on, and the row would say
#: "approved" while the filter excluded it.
_APPROVED_ITEM = (
    "(SELECT 1 FROM social_content_items i WHERE i.asset_id = a.id AND i.status IN ("
    + ", ".join(f"'{s}'" for s in APPROVED_ITEM_STATUSES) + "))"
)


def list_assets(org_id: int, *, kind: str = "", origin: str = "", search: str = "",
                provider: str = "", approval: str = "", limit: int = 40,
                offset: int = 0) -> list[dict]:
    where = ["a.org_id = %s"]
    params: list = [org_id]
    if kind in ("image", "video", "audio", "document", "subtitle"):
        where.append("a.kind = %s")
        params.append(kind)
    if origin in ("upload", "generated", "studio"):
        where.append("a.origin = %s")
        params.append(origin)
    if provider in PROVIDERS:
        where.append("a.provider = %s")
        params.append(provider)
    elif provider == "unspecified":
        # Rows written before the column existed. Their provenance is genuinely unknown, so
        # they are filterable as such rather than being guessed into a category.
        where.append("a.provider IS NULL")
    # Approval state is not a column on an asset and deliberately is not becoming one: an asset
    # is approved by virtue of an approved `social_content_items` row referencing it, and a
    # second copy of that fact would be a second source of truth for the thing the compliance
    # and approval modules own. So the filter is a subquery against the existing table.
    if approval == "approved":
        where.append(f"EXISTS {_APPROVED_ITEM}")
    elif approval == "unapproved":
        where.append(f"NOT EXISTS {_APPROVED_ITEM}")
    if search.strip():
        where.append(r"a.filename ILIKE %s ESCAPE '\'")
        params.append(f"%{_like_escape(search.strip()[:100])}%")
    params += [max(1, min(int(limit), 200)), max(0, int(offset))]
    # `approved` is selected as well as filtered on, from the same fragment, so the listing can
    # show the state it lets you filter by. Before this the filter existed and no row said which
    # side of it it was on, which meant an operator could narrow to "not approved" and still not
    # be able to tell, looking at any single row, why it was there.
    return q(f"""SELECT a.*, (a.probe IS NOT NULL) AS probed,
                        to_char(a.created_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') AS at,
                        (SELECT count(*) FROM media_variants v WHERE v.asset_id = a.id) AS variants,
                        (SELECT count(*) FROM media_variants v
                          WHERE v.asset_id = a.id AND v.status = 'ready') AS ready,
                        EXISTS {_APPROVED_ITEM} AS approved,
                        (SELECT count(*) FROM social_content_items i
                          WHERE i.asset_id = a.id) AS items
                   FROM media_assets a WHERE {' AND '.join(where)}
                  ORDER BY a.created_at DESC, a.id DESC LIMIT %s OFFSET %s""", tuple(params))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def get_asset(asset_id: int, org_id: int):
    return one("SELECT * FROM media_assets WHERE id = %s AND org_id = %s", (asset_id, org_id))


def asset_variants(asset_id: int) -> list[dict]:
    return q("""SELECT * FROM media_variants WHERE asset_id = %s
                 ORDER BY platform, array_position(
                   ARRAY['primary','thumbnail','cover','preview','caption','audio']::text[],
                   purpose)""", (asset_id,))


# ---------------- routes ----------------

@router.get("/admin/media", response_class=HTMLResponse)
def media_library(user=Depends(require_viewer), kind: str = "", origin: str = "",
                  search: str = "", provider: str = "", approval: str = "", page: int = 1,
                  msg: str = "", error: str = ""):
    """The media library: everything uploaded or generated, newest first."""
    org_id = require_org()
    page = max(1, int(page))
    rows = list_assets(org_id, kind=kind, origin=origin, search=search, provider=provider,
                       approval=approval, limit=40, offset=(page - 1) * 40)
    caps = video.capabilities()
    warn = ""
    if not caps["ffmpeg"][0]:
        warn = (f'<div class=warnbox><b>This host cannot inspect or convert media.</b> '
                f'{esc(caps["ffmpeg"][1])} Uploads are stored and queued; the worker does the '
                f'rest.</div>')

    body_rows = "".join(_asset_row(a) for a in rows) or \
        '<tr><td colspan=7 class=muted>Nothing uploaded yet.</td></tr>'
    kind_opts = "".join(
        f'<option value="{k}" {"selected" if k == kind else ""}>{k}</option>'
        for k in ("image", "video", "audio", "document", "subtitle"))
    origin_opts = "".join(
        f'<option value="{o}" {"selected" if o == origin else ""}>{o}</option>'
        for o in ("upload", "generated", "studio"))
    provider_opts = "".join(
        f'<option value="{p}" {"selected" if p == provider else ""}>'
        f'{esc(PROVIDER_LABELS[p])}</option>' for p in PROVIDERS)
    provider_opts += (f'<option value="unspecified" '
                      f'{"selected" if provider == "unspecified" else ""}>Unspecified</option>')
    approval_opts = "".join(
        f'<option value="{a}" {"selected" if a == approval else ""}>{label}</option>'
        for a, label in (("approved", "Approved"), ("unapproved", "Not approved")))

    return admin_page("Media library", f"""
<div class=row style="justify-content:space-between"><h1>Media library</h1>
<a class=btn href="/admin/media/upload">+ Upload</a></div>
{_flash(msg, error)}{warn}
<form class="card row" method=get style="align-items:flex-end">
  <div style="flex:1;min-width:160px"><label>Search filename</label>
    <input name=search value="{esc(search)}"></div>
  <div><label>Kind</label><select name=kind style="width:auto">
    <option value="">any</option>{kind_opts}</select></div>
  <div><label>Origin</label><select name=origin style="width:auto">
    <option value="">any</option>{origin_opts}</select></div>
  <div><label>Provider</label><select name=provider style="width:auto">
    <option value="">any</option>{provider_opts}</select></div>
  <div><label>Approval</label><select name=approval style="width:auto">
    <option value="">any</option>{approval_opts}</select></div>
  <button class=ghost>Filter</button>
</form>
<div class=card><table><tr><th></th><th>File</th><th>Kind</th><th>Size</th><th>Approval</th>
<th>Destinations</th><th>Uploaded</th></tr>{body_rows}</table></div>""",
                      "media", notify.unread_count(user["id"]))


def _preview(asset) -> str:
    """An inline player or image for one asset, on its own page.

    WHY THIS IS THE PAGE THAT GETS A REAL PLAYER. Reviewing a clip meant downloading it, opening
    it in something else, and coming back -- for footage that is often fifteen seconds long. The
    detail page is reached deliberately, one asset at a time, so the cost of streaming it is
    exactly what the person asked for.

    `preload="metadata"` rather than `auto`: the player shows its duration and first frame
    without pulling the whole file, which matters when the file is a 400 MB screen recording and
    the operator only wanted to check it is the right one.

    Everything is served through `/admin/media/{id}/download`, the existing authenticated route.
    No public URL is minted and nothing is proxied through a new path, so an asset is exactly as
    private as it was before it could be previewed.
    """
    source = f'/admin/media/{asset["id"]}/download'
    kind = asset["kind"]
    frame = ("background:#0a1628;border-radius:6px;max-width:100%;"
             "max-height:420px;display:block")
    if kind == "image":
        inner = f'<img src="{source}" alt="" style="{frame}">'
    elif kind == "video":
        inner = (f'<video src="{source}" controls preload="metadata" '
                 f'style="{frame};width:100%"></video>')
    elif kind == "audio":
        inner = f'<audio src="{source}" controls preload="metadata" style="width:100%"></audio>'
    elif kind == "subtitle":
        # Subtitles are text, and the useful preview is the text. Not fetched and inlined here:
        # that would mean reading the file on the web host to render a page, and the file may be
        # on S3. The link is the preview.
        inner = (f'<p class=muted>A subtitle track. '
                 f'<a href="{source}">Open it</a> to read the cues.</p>')
    else:
        inner = f'<p class=muted><a href="{source}">Download</a> to open this file.</p>'
    return f'<div class=card><b>Preview</b><div style="margin-top:8px">{inner}</div></div>'


def _thumb(asset) -> str:
    """A small preview for the listing, or a glyph when a real one would cost too much.

    IMAGES ONLY GET A REAL THUMBNAIL, and that is a bandwidth decision rather than an oversight.
    A listing is forty rows; forty `<video>` elements would each open a range request against
    whichever storage backend is configured, and on S3 that is forty signed reads to draw a
    table. An image is one request that was going to be small anyway.

    Video and audio get a glyph here and a real player on the detail page, which is where
    somebody who wants to watch something actually goes. `loading=lazy` so the images below the
    fold cost nothing until they are scrolled to.
    """
    kind = asset["kind"]
    if kind == "image":
        return (f'<a href="/admin/media/{asset["id"]}">'
                f'<img src="/admin/media/{asset["id"]}/download" alt="" loading="lazy" '
                f'style="width:64px;height:40px;object-fit:cover;border-radius:4px;'
                f'background:#0a1628"></a>')
    glyph = {"video": "&#9654;", "audio": "&#9834;", "subtitle": "&#8801;",
             "document": "&#9647;"}.get(kind, "&#9647;")
    return (f'<a href="/admin/media/{asset["id"]}" class=muted '
            f'style="display:inline-flex;align-items:center;justify-content:center;'
            f'width:64px;height:40px;border-radius:4px;background:#0a1628;'
            f'font-size:18px;text-decoration:none">{glyph}</a>')


def _approval_pill(asset) -> str:
    """Whether this asset is cleared for publication, in three states rather than two.

    "No draft exists" and "a draft exists and was not approved" are different situations for the
    person reading the row: the first needs somebody to write copy, the second needs a reviewer.
    Collapsing them into "not approved" would hide which.
    """
    if asset.get("approved"):
        return '<span class="pill ok">approved</span>'
    if int(asset.get("items") or 0):
        return '<span class="pill warn">in review</span>'
    return '<span class=muted>no draft</span>'


def _asset_row(asset) -> str:
    detail = f'/admin/media/{asset["id"]}'
    probed = "" if asset["probed"] else ' <span class="pill warn">not inspected yet</span>'
    dims = ""
    if asset["width"] and asset["height"]:
        dims = f'{asset["width"]}×{asset["height"]}'
    if asset["duration_s"]:
        dims += f' · {_mmss(float(asset["duration_s"]))}'
    variants = "—" if not asset["variants"] else \
        f'{asset["ready"]} of {asset["variants"]} ready'
    return (f'<tr><td>{_thumb(asset)}</td>'
            f'<td><a href="{detail}">{esc(asset["filename"])}</a>{probed}'
            f'<div class=muted>{esc(dims)}</div></td>'
            f'<td><span class=pill>{esc(asset["kind"])}</span>'
            f'<div class=muted>{esc(asset["origin"])}'
            f'{" &middot; " + esc(PROVIDER_LABELS.get(asset.get("provider"), asset.get("provider") or "")) if asset.get("provider") else ""}'
            f'</div></td>'
            f'<td class=muted>{_bytes(asset["bytes"])}</td>'
            f'<td>{_approval_pill(asset)}</td>'
            f'<td class=muted>{esc(variants)}</td>'
            f'<td class=muted style="white-space:nowrap">{esc(asset["at"])}</td></tr>')


@router.get("/admin/media/upload", response_class=HTMLResponse)
def upload_form(user=Depends(require_editor), error: str = ""):
    org_id = require_org()
    destinations = "".join(
        f'<label class=chk><input type=checkbox name=platforms value="{s.key}" checked>'
        f'{esc(s.label)}</label>' for s in PLATFORM_SPECS.values())
    notes = "".join(
        f'<tr><td><b>{esc(s.label)}</b></td>'
        f'<td class=muted>{esc(s.api_note)}'
        f'{"" if s.native_draft else " <b>No native draft:</b> a pre-publication item is an internal Growth OS draft."}'
        f'</td></tr>' for s in PLATFORM_SPECS.values())
    return admin_page("Upload media", f"""<h1>Upload media</h1>{_flash("", error)}
<p class=muted>Upload once and pick the destinations. Growth OS stores the original untouched,
works out what each platform can take, and builds only the versions that are possible. Nothing
is published without approval.</p>
<form method=post action="/admin/media/upload" enctype="multipart/form-data" class=card>
  <label>Files — up to {MAX_FILES_PER_UPLOAD} at a time</label>
  <input type=file name=files multiple required>
  <div class=muted style="margin-top:6px">Accepted: {esc(", ".join(sorted(storage.ALLOWED_TYPES)))}.
    Up to {storage.MAX_UPLOAD_BYTES // (1024 * 1024)} MB each.</div>
  <div style="margin-top:14px"><label>Prepare for</label><div>{destinations}</div>
    <div class=muted style="margin-top:6px">A destination that cannot take this file is
      reported with the reason, not silently skipped.</div></div>
  <button style="margin-top:14px">Upload</button>
</form>
<div class=card><b>What each destination's API actually allows</b>
  <table style="margin-top:8px">{notes}</table>
  <div class=muted style="margin-top:8px">These limits are configuration in
    <code>PLATFORM_SPECS</code>, not facts this application knows. Platforms change them.
    Verify against current platform documentation before trusting a refusal.</div></div>""",
                      "media", 0)


@router.post("/admin/media/upload")
async def upload(request: Request, user=Depends(require_editor)):
    """Accept one or more files, store each, queue probes, and plan destinations.

    One failing file does not lose the others: each is reported, and the successes are already
    recorded. A single transaction over twenty uploads would mean the twentieth file's bad
    extension discards nineteen stored objects whose bytes are already on disk.
    """
    org_id = require_org()
    form = await request.form()
    uploads = [f for f in form.getlist("files") if isinstance(f, UploadFile)
               and (f.filename or "").strip()]
    platforms = [str(p) for p in form.getlist("platforms")]
    if not uploads:
        raise HTTPException(400, "Choose at least one file.")
    if len(uploads) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(400, f"Up to {MAX_FILES_PER_UPLOAD} files at a time.")

    stored, failed = [], []
    for item in uploads:
        try:
            asset = store_upload(item, org_id=org_id, uploader_id=user["id"])
            stored.append(asset)
        except storage.StorageError as exc:
            failed.append(f"{item.filename}: {exc}")
        except Exception as exc:  # noqa: BLE001 - one bad file must not lose the rest
            log.exception("upload failed: %s", item.filename)
            failed.append(f"{item.filename}: {type(exc).__name__}")

    # Planning is deferred to a job per asset, because it needs the probe that is itself queued.
    # The job re-queues itself once if the probe has not landed, which is what makes the
    # ordering robust without the upload request waiting on ffprobe.
    for asset in stored:
        if platforms:
            jobs.enqueue("media_plan", {"asset_id": asset["id"], "platforms": platforms},
                         org_id=org_id, run_after_seconds=5,
                         idempotency_key=f"media_plan:{asset['id']}", max_attempts=5)

    if len(stored) == 1 and not failed:
        return RedirectResponse(f"/admin/media/{stored[0]['id']}?msg=Uploaded.", status_code=303)
    message = f"{len(stored)}+file(s)+uploaded."
    if failed:
        return RedirectResponse(
            f"/admin/media?msg={message}&error=" + "; ".join(failed)[:400].replace(" ", "+"),
            status_code=303)
    return RedirectResponse(f"/admin/media?msg={message}", status_code=303)


def sweep_unplanned(limit: int = 20) -> int:
    """Plan the renditions a waiting post needs when nobody asked for them, and keep re-checking
    the post until they are built.

    A post with media starts with every target in `processing`, and `publishing.attach_variants`
    moves a target on only once a primary rendition for its platform exists. Uploads plan theirs
    (`media_plan`), but posts filed by autopilot (carousels, videos), the video page and the
    creative tools did not, so their targets waited forever. This finds those targets and plans
    for them; a platform that cannot take the media gets a `skipped` decision, which
    `attach_variants` turns into an explanation rather than another wait. Idempotent: a target
    with any primary decision is not picked again.
    """
    rows = q("""SELECT t.item_id, i.org_id, i.asset_id,
                       array_agg(DISTINCT t.platform) AS platforms
                  FROM social_platform_targets t
                  JOIN social_content_items i ON i.id = t.item_id
                  JOIN media_assets a ON a.id = i.asset_id
                 WHERE t.status = 'processing' AND a.probe IS NOT NULL
                   AND t.updated_at > now() - interval '14 days'
                   AND NOT EXISTS (SELECT 1 FROM media_variants v
                                    WHERE v.asset_id = i.asset_id AND v.platform = t.platform
                                      AND v.purpose = 'primary')
              GROUP BY t.item_id, i.org_id, i.asset_id
                 LIMIT %s""", (limit,))
    for row in rows:
        try:
            plan_variants(row["asset_id"], row["org_id"], list(row["platforms"]))
        except Exception:  # noqa: BLE001 - one bad asset must not stop the others
            log.exception("could not plan renditions for item %s", row["item_id"])
            continue
        jobs.enqueue("publish_attach_variants", {"item_id": row["item_id"]},
                     org_id=row["org_id"], run_after_seconds=15,
                     idempotency_key=f"attach:{row['item_id']}:planned", max_attempts=12)
    return len(rows)


@jobs.handler("media_plan")
def plan_job(job: dict) -> dict:
    """Plan destinations once the probe has landed.

    Raising when the probe is not in yet is deliberate: `jobs.fail` reschedules with backoff, so
    this waits a minute and looks again rather than planning against unknown dimensions. After
    `max_attempts` it lands on /admin/jobs, which is the correct outcome if the probe itself is
    broken.
    """
    asset_id = int(job["payload"]["asset_id"])
    asset = one("SELECT org_id, probe FROM media_assets WHERE id = %s", (asset_id,))
    if asset is None:
        return {"skipped": "asset no longer exists"}
    if asset["probe"] is None:
        raise RuntimeError("The asset has not been inspected yet; waiting for media_probe.")
    return plan_variants(asset_id, asset["org_id"], job["payload"].get("platforms") or [])


@router.get("/admin/media/{asset_id}", response_class=HTMLResponse)
def asset_detail(asset_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    org_id = require_org()
    asset = get_asset(asset_id, org_id)
    if asset is None:
        raise HTTPException(404, "No such media asset.")
    variants = asset_variants(asset_id)
    duplicate = duplicate_of(org_id, asset["sha256"], asset_id)

    dup = "" if duplicate is None else (
        f'<div class=warnbox>The same file was already uploaded as '
        f'<a href="/admin/media/{duplicate["id"]}">{esc(duplicate["filename"])}</a>. '
        f'Reuse its versions rather than building them again.</div>')
    not_probed = "" if asset["probe"] is not None else (
        '<div class=warnbox>Not inspected yet, so destinations cannot be planned. The worker '
        'runs <code>media_probe</code>; check <a href="/admin/jobs">background jobs</a> if this '
        'persists.</div>')

    technical = []
    if asset["width"]:
        technical.append(f'{asset["width"]}×{asset["height"]}')
    if asset["duration_s"]:
        technical.append(_mmss(float(asset["duration_s"])))
    if asset["video_codec"]:
        technical.append(f'video {asset["video_codec"]}')
    if asset["audio_codec"]:
        technical.append(f'audio {asset["audio_codec"]}')

    chosen = {v["platform"] for v in variants}
    destinations = "".join(
        f'<label class=chk><input type=checkbox name=platforms value="{s.key}"'
        f'{" checked" if s.key in chosen or not chosen else ""}>{esc(s.label)}</label>'
        for s in PLATFORM_SPECS.values())

    return admin_page(asset["filename"][:40], f"""
<a href="/admin/media" class=muted>← Media library</a>
<h1 style="margin:6px 0 4px">{esc(asset["filename"])}</h1>
<div class=muted>{esc(asset["mime"])} · {_bytes(asset["bytes"])}
  {(" · " + esc(" · ".join(technical))) if technical else ""} · from {esc(asset["origin"])}</div>
{_flash(msg, error)}{dup}{not_probed}
{_preview(asset)}
<div class=two>
  <div class=card><b>Platform versions</b>
    <table style="margin-top:8px"><tr><th>Destination</th><th>Version</th><th>State</th></tr>
    {"".join(_variant_row(v, asset_id) for v in variants)
     or '<tr><td colspan=3 class=muted>No destinations planned yet.</td></tr>'}</table>
    <div class=muted style="margin-top:8px"><b>Skipped</b> means the platform cannot take this
      source and a retry will not change that; the reason says why. <b>Failed</b> means the
      conversion itself went wrong and is worth retrying.</div>
  </div>
  <div>
    <form method=post action="/admin/media/{asset_id}/plan" class=card>
      <b>Prepare for destinations</b>
      <div style="margin-top:8px">{destinations}</div>
      <button style="margin-top:12px" {"disabled" if asset["probe"] is None else ""}>
        Plan and build versions</button>
      <div class=muted style="margin-top:6px">Re-planning updates a stale decision and leaves
        finished versions alone.</div>
    </form>
    <div class=card><b>Original</b>
      <div class=muted style="margin-top:6px">Never modified. Every version is derived from it,
        so a version can always be deleted and rebuilt.</div>
      <a class="btn ghost" style="margin-top:10px"
         href="/admin/media/{asset_id}/download">Download original</a></div>
  </div>
</div>""", "media", notify.unread_count(user["id"]))


def _variant_row(variant, asset_id: int) -> str:
    cls = {"ready": "ok", "failed": "bad", "skipped": "warn", "processing": "warn",
           "planned": ""}[variant["status"]]
    label = PLATFORM_SPECS[variant["platform"]].label if variant["platform"] in PLATFORM_SPECS \
        else variant["platform"]
    link = ""
    if variant["status"] == "ready" and variant["storage_key"]:
        link = (f' <a href="/admin/media/{asset_id}/variant/{variant["id"]}">download</a>')
    retry = ""
    if variant["status"] == "failed":
        retry = (f'<form method=post action="/admin/media/{asset_id}/variant/{variant["id"]}/retry"'
                 f' style="display:inline">'
                 f'<button class=ghost style="padding:3px 8px">Retry</button></form>')
    dims = ""
    if variant["width"]:
        dims = f'{variant["width"]}×{variant["height"]}'
    if variant["bytes"]:
        dims += f' · {_bytes(variant["bytes"])}'
    return (f'<tr><td>{esc(label)}</td>'
            f'<td>{esc(variant["purpose"])}<div class=muted>{esc(dims)}</div></td>'
            f'<td><span class="pill {cls}">{esc(variant["status"])}</span>{link} {retry}'
            f'<div class=muted style="max-width:320px;overflow-wrap:anywhere">'
            f'{esc(variant["note"] or "")}</div></td></tr>')


@router.post("/admin/media/{asset_id}/plan")
async def plan_route(asset_id: int, request: Request, user=Depends(require_editor)):
    org_id = require_org()
    form = await request.form()
    result = plan_variants(asset_id, org_id, [str(p) for p in form.getlist("platforms")])
    return RedirectResponse(
        f"/admin/media/{asset_id}?msg={result['planned']}+planned,+{result['skipped']}+skipped.",
        status_code=303)


@router.post("/admin/media/{asset_id}/variant/{variant_id}/retry")
def retry_variant(asset_id: int, variant_id: int, user=Depends(require_editor)):
    """Re-queue a failed conversion.

    The idempotency key is cleared first: `jobs.enqueue` would otherwise find the old key and
    return the completed job instead of queueing new work, which is right for a duplicate
    request and wrong for a deliberate retry.
    """
    org_id = require_org()
    variant = one("""SELECT v.id, v.status FROM media_variants v
                      WHERE v.id = %s AND v.asset_id = %s AND v.org_id = %s""",
                  (variant_id, asset_id, org_id))
    if variant is None:
        raise HTTPException(404, "No such version.")
    if variant["status"] != "failed":
        raise HTTPException(400, f"Only a failed version can be retried; this one is "
                                 f"{variant['status']}.")
    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key = %s AND status IN ('done', 'failed', 'cancelled')""",
      (f"media_variant:{variant_id}",))
    q("UPDATE media_variants SET status = 'planned', note = '' WHERE id = %s", (variant_id,))
    jobs.enqueue("media_build_variant", {"variant_id": variant_id}, org_id=org_id,
                 idempotency_key=f"media_variant:{variant_id}", max_attempts=3)
    audit("media_variant_retried", f"variant #{variant_id}", f"asset #{asset_id}")
    return RedirectResponse(f"/admin/media/{asset_id}?msg=Retrying.", status_code=303)


@router.get("/admin/media/{asset_id}/download")
def download_asset(asset_id: int, user=Depends(require_viewer)):
    org_id = require_org()
    asset = get_asset(asset_id, org_id)
    if asset is None:
        raise HTTPException(404, "No such media asset.")
    return _stream(asset["storage_key"], asset["filename"], asset["mime"], asset["bytes"])


@router.get("/admin/media/{asset_id}/variant/{variant_id}")
def download_variant(asset_id: int, variant_id: int, user=Depends(require_viewer)):
    org_id = require_org()
    variant = one("""SELECT v.*, a.filename AS source_name FROM media_variants v
                       JOIN media_assets a ON a.id = v.asset_id
                      WHERE v.id = %s AND v.asset_id = %s AND v.org_id = %s""",
                  (variant_id, asset_id, org_id))
    if variant is None or not variant["storage_key"]:
        raise HTTPException(404, "That version is not available.")
    name = (f'{Path(variant["source_name"]).stem}-{variant["platform"]}-{variant["purpose"]}'
            f'{Path(variant["storage_key"]).suffix}')
    return _stream(variant["storage_key"], name, variant["mime"] or "application/octet-stream",
                   variant["bytes"])


def _stream(key: str, filename: str, mime: str, size) -> StreamingResponse:
    """Stream a stored object as a download.

    `Content-Disposition: attachment` and `nosniff` together: the MIME type came from our own
    allow-list, but the bytes are still attacker-supplied content served from our origin, and
    forcing a download rather than inline rendering is what stops it executing in an admin's
    session.
    """
    try:
        stream = storage.open_stream(key)
    except storage.StorageError as exc:
        raise HTTPException(410, str(exc))
    headers = {
        "Content-Disposition": f'attachment; filename="{filename.replace(chr(34), "")}"',
        "X-Content-Type-Options": "nosniff",
    }
    if size:
        headers["Content-Length"] = str(size)
    return StreamingResponse(stream, media_type=mime, headers=headers)


# ---------------- small renderers ----------------

def _flash(msg: str, error: str) -> str:
    out = f'<div class=flash>{esc(msg)}</div>' if msg else ""
    return out + (f'<div class=badbox>{esc(error)}</div>' if error else "")


def _bytes(n) -> str:
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"
