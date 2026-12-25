"""The feedback loop: what each published post achieved, and what the generators learn from it.

    published post -> social_post_metrics (collected per platform, as the platform reports it)
                   -> content_performance (scored against the same platform's other posts)
                   -> content_playbooks   (per-platform guidelines from winners vs losers)
                   -> every generator      (text, carousel, video, autopilot read the playbook)

Rules this module keeps, because a learning loop that breaks them is worse than none:

* **Per platform, never across.** A LinkedIn post is compared with LinkedIn posts. Reddit's
  score, an X impression and a Telegram view are different quantities; a cross-platform number
  would teach the model nothing true.
* **No invented figures.** A post whose platform reports nothing is not scored; it is not a zero.
  A platform needs `MIN_POSTS` scored posts before it gets a playbook.
* **Evidence, not vibes.** Every guideline carries the comparison it came from. The model only
  phrases what the statistics show; the deterministic lifts are stored beside it.
* **Learning never outranks the rules.** Guidelines are checked against the compliance gate and
  the brand-claim rules before they are stored, and generators are told they are preferences
  that never override compliance, the news-led structure or the mandatory advertisement.
* **Keep exploring.** The guidance asks for roughly one in five pieces to try something new, so
  the loop does not narrow onto one formula and stop learning.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from statistics import mean
from typing import Any

from .db import one, q

log = logging.getLogger(__name__)

#: A platform needs this many scored posts before a playbook is written for it.
MIN_POSTS = int(os.getenv("FEEDBACK_MIN_POSTS", "8"))
#: Posts are scored once they are this old: early figures mostly measure the posting hour.
SCORE_AFTER_HOURS = int(os.getenv("FEEDBACK_SCORE_AFTER_HOURS", "24"))
#: The comparison window.
WINDOW_DAYS = int(os.getenv("FEEDBACK_WINDOW_DAYS", "120"))
#: Rewrite a playbook when this many posts were scored since it was written, or it is a week old.
RELEARN_NEW_POSTS = int(os.getenv("FEEDBACK_RELEARN_NEW_POSTS", "3"))

#: Reach in each platform's vocabulary (whichever is present first).
REACH_KEYS = ("impressions", "impression_count", "views", "view_count", "video_views", "reach",
              "plays", "play_count")
#: Engagement in each platform's vocabulary, with a weight for how much intent it shows.
ENGAGEMENT_WEIGHTS: dict[str, float] = {
    "likes": 1, "like_count": 1, "reactions": 1, "favourites": 1, "favourites_count": 1,
    "upvotes": 1, "score": 1,
    "comments": 2, "comment_count": 2, "replies": 2, "reply_count": 2,
    "shares": 3, "share_count": 3, "reposts": 3, "repost_count": 3, "retweet_count": 3,
    "reblogs_count": 3, "quote_count": 3,
    "saves": 3, "saved": 3, "bookmarks": 3, "bookmark_count": 3,
    "clicks": 1.5, "link_clicks": 1.5, "engagement": 1,
}


def enabled() -> bool:
    return os.getenv("FEEDBACK_LOOP", "true").strip().lower() not in ("0", "false", "no", "off")


# =============================================================================================
# Scoring
# =============================================================================================

def reach_and_engagement(metrics: dict[str, Any]) -> tuple[int | None, float | None]:
    """(reach, weighted engagement) from one platform's own metric names. None = not reported."""
    reach = None
    for key in REACH_KEYS:
        if isinstance(metrics.get(key), (int, float)) and metrics[key] > 0:
            reach = int(metrics[key])
            break
    parts = [float(metrics[k]) * w for k, w in ENGAGEMENT_WEIGHTS.items()
             if isinstance(metrics.get(k), (int, float))]
    return reach, (sum(parts) if parts else None)


def _features(target: dict, item: dict | None, run: dict | None) -> dict[str, Any]:
    """What the content was, in terms a comparison can use."""
    body = str((item or {}).get("body") or "")
    try:
        from . import connectors
        body = connectors._text_of(target, target["platform"]) or body
    except Exception:  # noqa: BLE001 - the item body is a fine fallback
        pass
    brief = (run or {}).get("editorial_brief") or {}
    creative = brief.get("creative_brief") or {}
    published = target.get("published_at")
    words = len(body.split())
    fmt = "text"
    if item is not None:
        kinds = [str(a.get("kind") or "") for a in _assets(item)]
        fmt = "video" if "video" in kinds else ("carousel" if kinds.count("image") > 1 else
                                                  ("image" if "image" in kinds else "text"))
    first = re.split(r"(?<=[.!?\n])\s", body.strip(), maxsplit=1)[0] if body.strip() else ""
    return {
        "format": fmt,
        "source": str((run or {}).get("source_type") or "manual"),
        "angle": str((run or {}).get("angle") or ""),
        "category": str(brief.get("category") or ""),
        "hook_style": str((creative.get("hook") or {}).get("style") or ""),
        "opens_with_question": first.rstrip().endswith("?"),
        "opens_with_number": bool(re.match(r"^\W*\d", first)),
        "length": "short" if words < 60 else ("medium" if words < 180 else "long"),
        "words": words,
        "hashtags": len(re.findall(r"(?<!\w)#\w+", body)),
        "has_link": bool(re.search(r"https?://", body)),
        "hour_ist": _hour_ist(published),
        "weekday": published.strftime("%a") if published else "",
    }


def _hour_ist(published) -> int | None:
    """Hour of day in India (UTC+5:30), where the audience is."""
    if not published:
        return None
    utc = published.astimezone(timezone.utc)
    return ((utc.hour * 60 + utc.minute + 330) // 60) % 24


def _assets(item: dict) -> list[dict]:
    try:
        from . import social
        return social.assets_of(int(item["id"])) or []
    except Exception:  # noqa: BLE001
        return []


def score_all(org_id: int) -> int:
    """Refresh `content_performance` for an organisation. Returns how many posts were scored."""
    rows = q("""SELECT t.*, m.metrics AS latest, m.available
                  FROM social_platform_targets t
                  JOIN LATERAL (
                    SELECT metrics, available FROM social_post_metrics mm
                     WHERE mm.target_id = t.id AND mm.available
                     ORDER BY collected_at DESC LIMIT 1) m ON true
                 WHERE t.org_id = %s AND t.status = 'published'
                   AND t.published_at > now() - make_interval(days => %s)
                   AND t.published_at < now() - make_interval(hours => %s)""",
             (org_id, WINDOW_DAYS, SCORE_AFTER_HOURS))
    by_platform: dict[str, list[dict]] = {}
    for row in rows:
        reach, engagement = reach_and_engagement(row["latest"] or {})
        if engagement is None:
            continue
        row["_reach"], row["_eng"] = reach, engagement
        by_platform.setdefault(row["platform"], []).append(row)

    scored = 0
    for platform, posts in by_platform.items():
        # Engagement per impression when most posts report reach; weighted engagement otherwise.
        with_reach = [p for p in posts if p["_reach"]]
        use_rate = len(with_reach) >= max(3, 0.6 * len(posts))
        pool = with_reach if use_rate else posts
        for p in pool:
            p["_raw"] = (p["_eng"] / p["_reach"]) if use_rate else p["_eng"]
        ordered = sorted(pool, key=lambda p: p["_raw"])
        n = len(ordered)
        for rank, p in enumerate(ordered):
            pct = 100.0 * (rank + 0.5) / n if n else None
            item = one("SELECT * FROM social_content_items WHERE id = %s AND org_id = %s",
                       (p["item_id"], org_id)) if p.get("item_id") else None
            run = one("SELECT * FROM content_runs WHERE id = %s AND org_id = %s",
                      (item["content_run_id"], org_id)) \
                if item and item.get("content_run_id") else None
            playbooks = ((run or {}).get("editorial_brief") or {}).get("playbooks") or {}
            q("""INSERT INTO content_performance
                   (target_id, org_id, platform, item_id, content_run_id, percentile, basis,
                    raw_score, reach, engagement, metrics, features, playbooks, published_at,
                    scored_at)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,now())
                 ON CONFLICT (target_id) DO UPDATE SET
                   percentile = EXCLUDED.percentile, basis = EXCLUDED.basis,
                   raw_score = EXCLUDED.raw_score, reach = EXCLUDED.reach,
                   engagement = EXCLUDED.engagement, metrics = EXCLUDED.metrics,
                   features = EXCLUDED.features, playbooks = EXCLUDED.playbooks,
                   scored_at = now()""",
              (p["id"], org_id, platform, p.get("item_id"), (item or {}).get("content_run_id"),
               round(pct, 2) if pct is not None else None,
               "engagement per impression" if use_rate else "weighted engagement",
               p["_raw"], p["_reach"], p["_eng"], json.dumps(p["latest"] or {}),
               json.dumps(_features(p, item, run), default=str), json.dumps(playbooks),
               p["published_at"]))
            scored += 1
    return scored


# =============================================================================================
# Learning
# =============================================================================================

_CATEGORICAL = ("format", "source", "angle", "category", "hook_style", "length", "weekday",
                "opens_with_question", "opens_with_number", "has_link")


def lifts(posts: list[dict]) -> list[dict]:
    """Average percentile by feature value, against the platform average. Values seen at least
    twice only; sorted by how far they move the average."""
    if not posts:
        return []
    overall = mean(float(p["percentile"]) for p in posts)
    out = []
    for feat in _CATEGORICAL:
        groups: dict[str, list[float]] = {}
        for p in posts:
            value = (p.get("features") or {}).get(feat)
            if value in (None, ""):
                continue
            groups.setdefault(str(value), []).append(float(p["percentile"]))
        if len(groups) < 2:
            continue
        for value, pcts in groups.items():
            if len(pcts) >= 2:
                out.append({"feature": feat, "value": value, "n": len(pcts),
                            "avg_percentile": round(mean(pcts), 1),
                            "lift": round(mean(pcts) - overall, 1)})
    hours = [(p["features"].get("hour_ist"), float(p["percentile"])) for p in posts
             if (p.get("features") or {}).get("hour_ist") is not None]
    buckets: dict[str, list[float]] = {}
    for hour, pct in hours:
        label = ("06-11" if 6 <= hour < 12 else "12-16" if hour < 17 else
                 "17-21" if 17 <= hour < 22 else "22-05")
        buckets.setdefault(label, []).append(pct)
    for label, pcts in buckets.items():
        if len(pcts) >= 2 and len(buckets) > 1:
            out.append({"feature": "posting_hour_ist", "value": label, "n": len(pcts),
                        "avg_percentile": round(mean(pcts), 1),
                        "lift": round(mean(pcts) - overall, 1)})
    return sorted(out, key=lambda r: -abs(r["lift"]))


def _post_text(target_id: int) -> str:
    row = one("""SELECT t.platform, t.body AS tbody, i.body AS ibody, i.title
                   FROM social_platform_targets t
              LEFT JOIN social_content_items i ON i.id = t.item_id
                  WHERE t.id = %s""", (target_id,))
    if row is None:
        return ""
    return " ".join(str(row.get("tbody") or row.get("ibody") or row.get("title") or "").split())


def _safe(guideline: str) -> bool:
    """A guideline may not smuggle in what the compliance gate or the brand rules forbid."""
    from . import brand_promotion, compliance
    if brand_promotion._unverified_claims(guideline):  # noqa: SLF001 - same policy table
        return False
    try:
        return compliance.check(guideline, "internal", kind="internal").ok
    except Exception:  # noqa: BLE001
        return False


def _deterministic_guidelines(table: list[dict]) -> list[dict]:
    """Guidelines straight from the lifts, used when the model is unavailable."""
    names = {"format": "Format", "hook_style": "Hook style", "length": "Length",
             "opens_with_question": "Opening with a question", "posting_hour_ist":
             "Posting window (IST)", "category": "Topic category", "weekday": "Day",
             "has_link": "A link in the post", "opens_with_number": "Opening with a number",
             "angle": "Angle", "source": "Source"}
    out = []
    for row in [r for r in table if abs(r["lift"]) >= 8][:6]:
        better = row["lift"] > 0
        label = names.get(row["feature"], row["feature"])
        value = {"True": "yes", "False": "no"}.get(row["value"], row["value"])
        out.append({"guideline": (f"{'Prefer' if better else 'Avoid'} {label.lower()}: "
                                  f"{value}."),
                    "evidence": (f"{row['n']} posts averaged the {row['avg_percentile']:.0f}th "
                                 f"percentile ({row['lift']:+.0f} vs this platform's average).")})
    return out


def learn(org_id: int, platform: str) -> dict | None:
    """Write a new playbook for one platform from its scored posts. None when too few."""
    posts = q("""SELECT * FROM content_performance
                  WHERE org_id = %s AND platform = %s AND percentile IS NOT NULL
                    AND published_at > now() - make_interval(days => %s)
               ORDER BY percentile DESC""", (org_id, platform, WINDOW_DAYS))
    if len(posts) < MIN_POSTS:
        return None
    table = lifts(posts)
    k = max(2, len(posts) // 4)
    top, bottom = posts[:k], posts[-k:]
    basis = posts[0]["basis"]
    guidelines: list[dict] = []
    written_by = "statistics"
    try:
        from . import llm
        sample = lambda rows: [{"percentile": float(r["percentile"]),  # noqa: E731
                                "features": {f: (r["features"] or {}).get(f) for f in
                                             ("format", "hook_style", "length",
                                              "opens_with_question", "hour_ist")},
                                "text": _post_text(r["target_id"])[:600]} for r in rows[:5]]
        out = llm.complete_json(
            f"You are improving future {platform} posts for VyomQuant (an algorithmic crypto "
            f"trading platform) from real results. Posts are ranked by {basis} against other "
            f"{platform} posts from the same account.\n\n"
            f"TOP POSTS:\n{json.dumps(sample(top), ensure_ascii=False)}\n\n"
            f"BOTTOM POSTS:\n{json.dumps(sample(bottom), ensure_ascii=False)}\n\n"
            f"FEATURE LIFTS (avg percentile by feature value, vs the average):\n"
            f"{json.dumps(table[:12])}\n\n"
            "Write 3-7 specific, testable guidelines for the next posts on this platform: what "
            "to do more of and what to stop. Each must be supported by the data above; quote "
            "the supporting comparison in `evidence`. Style, structure, length, hook, format "
            "and timing only. Never suggest profit or return claims, price predictions, urgency, "
            "or dropping disclaimers, sources or the VyomQuant call to action.\n"
            'JSON: {"guidelines": [{"guideline": "...", "evidence": "..."}]}',
            task="text", max_tokens=1200)
        for g in (out.get("guidelines") or [])[:7]:
            text = " ".join(str((g or {}).get("guideline") or "").split())[:300]
            ev = " ".join(str((g or {}).get("evidence") or "").split())[:300]
            if text and ev and _safe(text):
                guidelines.append({"guideline": text, "evidence": ev})
        if guidelines:
            written_by = "grok"
    except Exception:  # noqa: BLE001 - statistics alone still produce a playbook
        log.warning("feedback: model guidelines failed for %s/%s", org_id, platform,
                    exc_info=True)
    if not guidelines:
        guidelines = [g for g in _deterministic_guidelines(table) if _safe(g["guideline"])]
    if not guidelines:
        return None
    last = one("SELECT max(version) AS v FROM content_playbooks WHERE org_id = %s AND "
               "platform = %s", (org_id, platform))
    paused = one("SELECT paused FROM content_playbooks WHERE org_id = %s AND platform = %s "
                 "AND active", (org_id, platform))
    q("UPDATE content_playbooks SET active = false WHERE org_id = %s AND platform = %s",
      (org_id, platform))
    return one("""INSERT INTO content_playbooks (org_id, platform, version, guidelines, stats,
                                                 sample_size, written_by, active, paused)
                  VALUES (%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,true,%s) RETURNING *""",
               (org_id, platform, int((last or {}).get("v") or 0) + 1, json.dumps(guidelines),
                json.dumps({"basis": basis, "lifts": table[:15],
                            "top": [int(r["target_id"]) for r in top],
                            "bottom": [int(r["target_id"]) for r in bottom]}),
                len(posts), written_by, bool((paused or {}).get("paused"))))


# =============================================================================================
# Using what was learned
# =============================================================================================

def active_playbook(org_id: int, platform: str) -> dict | None:
    if not enabled():
        return None
    return one("""SELECT * FROM content_playbooks
                   WHERE org_id = %s AND platform = %s AND active AND NOT paused""",
               (org_id, platform))


def guidance(org_id: int, platforms: list[str] | str) -> tuple[str, dict[str, int]]:
    """The learned guidance for these platforms as prompt text, and the versions used.

    Empty when there is nothing learned yet. Phrased as preferences under the rules, with an
    instruction to keep experimenting.
    """
    if isinstance(platforms, str):
        platforms = [platforms]
    blocks, used = [], {}
    for platform in dict.fromkeys(p for p in platforms if p):
        try:
            book = active_playbook(org_id, platform)
        except Exception:  # noqa: BLE001 - a missing table must never stop generation
            book = None
        if not book or not book.get("guidelines"):
            continue
        used[platform] = int(book["version"])
        lines = "\n".join(f"- {g['guideline']} ({g['evidence']})" for g in book["guidelines"])
        blocks.append(f"{platform} (playbook v{book['version']}, from {book['sample_size']} of "
                      f"this account's own posts):\n{lines}")
    if not blocks:
        return "", {}
    return ("WHAT HAS WORKED FOR THIS ACCOUNT (learned from real engagement; preferences, not "
            "rules -- they never override compliance, sources, the news-led structure or the "
            "mandatory VyomQuant advertisement and disclaimer. Keep roughly one in five pieces "
            "trying something different so the account keeps learning):\n"
            + "\n\n".join(blocks)), used


VIDEO_PLATFORMS = ("youtube", "instagram", "tiktok")
CAROUSEL_PLATFORMS = ("instagram", "linkedin")


# =============================================================================================
# Scheduling
# =============================================================================================

def sweep() -> int:
    """Score recent posts and rewrite stale playbooks. Throttled to once an hour per process."""
    global _LAST_SWEEP
    if not enabled():
        return 0
    now = datetime.now(timezone.utc).timestamp()
    if now - _LAST_SWEEP < 3600:
        return 0
    _LAST_SWEEP = now
    rewritten = 0
    for org in q("SELECT DISTINCT org_id FROM social_platform_targets WHERE status = "
                 "'published' AND published_at > now() - make_interval(days => %s)",
                 (WINDOW_DAYS,)):
        org_id = int(org["org_id"])
        try:
            score_all(org_id)
            for row in q("""SELECT platform, count(*) AS n, max(scored_at) AS last_scored
                              FROM content_performance
                             WHERE org_id = %s AND percentile IS NOT NULL
                          GROUP BY platform""", (org_id,)):
                if row["n"] < MIN_POSTS:
                    continue
                book = one("""SELECT sample_size, created_at FROM content_playbooks
                               WHERE org_id = %s AND platform = %s AND active""",
                           (org_id, row["platform"]))
                stale = book is None or row["n"] - int(book["sample_size"]) >= RELEARN_NEW_POSTS \
                    or (datetime.now(timezone.utc) - book["created_at"]).days >= 7
                if stale and learn(org_id, row["platform"]):
                    rewritten += 1
        except Exception:  # noqa: BLE001 - one organisation must not stop the sweep
            log.exception("feedback sweep failed for org %s", org_id)
    return rewritten


_LAST_SWEEP = 0.0
