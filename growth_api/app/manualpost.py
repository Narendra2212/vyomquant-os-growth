"""Post-by-hand destinations: content for a platform that is not connected yet.

Every format (text, carousel, short video, long video) is produced for every platform, connected
or not. A connected destination posts automatically; for a platform with no connected account the
pipeline files the same item against a *manual* destination of that platform. The item goes
through the compliance gate and Review exactly like any other; once approved it waits in the
manual posting queue with a copy-and-download pack instead of being scheduled.

A manual destination is an ordinary `social_destinations` row with `connection_mode = 'manual'`,
on a placeholder account with no token. That is what makes it safe: no connector can publish
through an account that holds no credential, so a stray "publish now" fails with an error rather
than posting somewhere. Autopilot never schedules one (`is_manual`), and the Create page lists
them separately from the connected destinations.
"""
from __future__ import annotations

from . import media, social
from .db import one, q

#: The platforms each format is produced for when posted by hand, in display order. A carousel
#: is a set of images and a video a clip, so a platform is offered only if its spec accepts that
#: media kind: the per-platform renditions (sizes, lengths) are built from the same spec, and a
#: platform that takes no images (LinkedIn's API) would fail that step and block approval. Those
#: platforms still get the caption from the Text posts tab; the files are in the media library.
_ORDER = ("youtube", "instagram", "tiktok", "facebook", "x", "linkedin", "threads", "pinterest",
          "bluesky", "mastodon", "telegram", "discord", "whatsapp")
_KIND = {"carousel": "image", "video": "video"}
FORMAT_PLATFORMS: dict[str, tuple[str, ...]] = {
    fmt: tuple(p for p in _ORDER
               if p in media.PLATFORM_SPECS and kind in media.PLATFORM_SPECS[p].accepts)
    for fmt, kind in _KIND.items()}


def not_offered(fmt: str) -> list[str]:
    """Platforms in the display order that cannot take this format's media by hand-post."""
    return [p for p in _ORDER if p not in FORMAT_PLATFORMS.get(fmt, ())]


LABELS = {"youtube": "YouTube (long video + Short)", "instagram": "Instagram",
          "tiktok": "TikTok", "facebook": "Facebook", "x": "X", "linkedin": "LinkedIn",
          "threads": "Threads", "pinterest": "Pinterest", "bluesky": "Bluesky",
          "mastodon": "Mastodon", "telegram": "Telegram", "discord": "Discord",
          "whatsapp": "WhatsApp channel"}

#: Where a person goes to post on each platform; the export pack links to it.
SUBMIT_URLS = {
    "instagram": "https://www.instagram.com/", "facebook": "https://www.facebook.com/",
    "linkedin": "https://www.linkedin.com/feed/", "x": "https://x.com/compose/post",
    "threads": "https://www.threads.net/", "tiktok": "https://www.tiktok.com/upload",
    "pinterest": "https://www.pinterest.com/pin-creation-tool/",
    "bluesky": "https://bsky.app/", "mastodon": "https://mastodon.social/",
    "telegram": "https://web.telegram.org/", "discord": "https://discord.com/app",
    "whatsapp": "https://web.whatsapp.com/", "youtube": "https://studio.youtube.com/",
    "reddit": "https://www.reddit.com/submit", "tradingview": "https://www.tradingview.com/chart/",
}

EXTERNAL_ID = "manual"


def label(platform: str) -> str:
    if platform in LABELS:
        return LABELS[platform]
    spec = media.PLATFORM_SPECS.get(platform)
    return spec.label if spec else platform


def is_manual(dest: dict | None) -> bool:
    return bool(dest) and dest.get("connection_mode") == "manual"


def connected_platforms(org_id: int) -> set[str]:
    """Platforms with at least one active destination that posts automatically."""
    return {d["platform"] for d in social.list_destinations(org_id)
            if d["status"] in social.PUBLISHABLE_STATUS and not is_manual(d)}


def unconnected(org_id: int, fmt: str) -> list[str]:
    """The platforms this format is made for that have no automatic destination."""
    have = connected_platforms(org_id)
    return [p for p in FORMAT_PLATFORMS.get(fmt, ()) if p not in have]


def ensure_destination(org_id: int, platform: str, user: dict) -> dict:
    """The org's post-by-hand destination for `platform`, created active on first use.

    Active and confirmed on creation because there is nothing to verify: no credential is held
    and the last step is the person who asked for it. `promotional_allowed` is true because the
    destination is the organisation's own profile on that platform, posted by its own staff."""
    if platform not in media.PLATFORM_SPECS:
        raise ValueError(f"Unknown platform {platform!r}.")
    account = one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name,
                                                  status, connected_by)
                     VALUES (%s,%s,%s,%s,'connected',%s)
                     ON CONFLICT (org_id, platform, external_id)
                       DO UPDATE SET updated_at = now()
                     RETURNING *""",
                  (org_id, platform, EXTERNAL_ID, f"{label(platform)} (post by hand)",
                   user["id"]))
    existing = one("""SELECT * FROM social_destinations
                       WHERE org_id = %s AND platform = %s AND external_destination_id = %s""",
                   (org_id, platform, EXTERNAL_ID))
    if existing is None or existing["connection_mode"] != "manual":
        social.create_destination(
            org_id=org_id, account_id=account["id"], platform=platform,
            external_destination_id=EXTERNAL_ID,
            destination_name=f"{label(platform)} (post by hand)",
            destination_type="profile", connection_mode="manual", created_by=user["id"])
    return one("""UPDATE social_destinations
                     SET status = 'active', promotional_allowed = true,
                         posting_confirmed_at = COALESCE(posting_confirmed_at, now()),
                         posting_confirmed_by = COALESCE(posting_confirmed_by, %s),
                         updated_at = now()
                   WHERE org_id = %s AND platform = %s AND external_destination_id = %s
                   RETURNING *""", (user["id"], org_id, platform, EXTERNAL_ID))


def destinations_for(org_id: int, platforms: list[str], fmt: str, user: dict) -> list[int]:
    """Manual destination ids for the chosen platforms, skipping any this format is not made for
    or that is already connected (it posts automatically instead)."""
    allowed = set(unconnected(org_id, fmt))
    return [ensure_destination(org_id, p, user)["id"]
            for p in dict.fromkeys(platforms) if p in allowed]


def manual_target_ids(item_id: int) -> set[int]:
    """Targets of this item whose destination is posted by hand."""
    return {r["id"] for r in q("""SELECT t.id FROM social_platform_targets t
                                     JOIN social_destinations d ON d.id = t.destination_id
                                    WHERE t.item_id = %s AND d.connection_mode = 'manual'""",
                                 (item_id,))}


def pack(target: dict, dest: dict | None) -> dict:
    """The copy-and-download pack for a target on a manual destination: the text, every media
    file attached to the item in order, and where to post it."""
    assets = social.assets_of(target["item_id"]) if target.get("item_id") else []
    files = [{"id": a["id"], "filename": a.get("filename") or "", "kind": a.get("kind") or ""}
             for a in assets]
    return {"platform": target["platform"], "label": label(target["platform"]),
            "submit_url": SUBMIT_URLS.get(target["platform"], ""),
            "title": (target.get("title") or "").strip(),
            "body": (target.get("body") or "").strip(), "files": files}
