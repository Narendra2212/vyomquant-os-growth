"""What to do with each live article, from how it does in Google.

The rules are plain thresholds, written so that a reviewer can disagree with them. They compare the
last 28 days Google has reported with the 28 before. An article gets one piece of advice at most, and
pressing the button writes a new version that a person approves; nothing here changes a live page.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from . import blog, blogfigures, blognews, blogseo
from .db import one, q

log = logging.getLogger(__name__)

#: A page needs some weeks before its numbers mean anything.
YOUNG_DAYS = 28
UNSEEN_DAYS = 60


def numbers(slug: str) -> dict:
    """Two periods of 28 days: `{clicks, shown, position, clicks_before, shown_before}`."""
    end = one("SELECT max(day) AS day FROM blog_search_days")["day"]
    if end is None:
        return {"clicks": 0, "shown": 0, "position": None, "clicks_before": 0, "shown_before": 0}
    return one("""SELECT coalesce(sum(clicks) FILTER (WHERE day > %(mid)s), 0)::int AS clicks,
                         coalesce(sum(impressions) FILTER (WHERE day > %(mid)s), 0)::int AS shown,
                         (sum(position * impressions) FILTER (WHERE day > %(mid)s)
                          / nullif(sum(impressions) FILTER (WHERE day > %(mid)s), 0))::float AS position,
                         coalesce(sum(clicks) FILTER (WHERE day <= %(mid)s), 0)::int AS clicks_before,
                         coalesce(sum(impressions) FILTER (WHERE day <= %(mid)s), 0)::int AS shown_before
                    FROM blog_search_days WHERE slug = %(slug)s AND day > %(start)s AND day <= %(end)s""",
               {"slug": slug, "end": end, "mid": end - timedelta(days=28), "start": end - timedelta(days=56)})


def unanswered(target: dict, queries: list[dict]) -> list[str]:
    """Searches the page was shown for whose words the text does not even contain."""
    article = blog.article_of(target)
    text = f"{article['title']} {blogfigures.strip(article['body'])}"
    return [x["query"] for x in queries if not blogseo.has(text, x["query"])]


def advise(target: dict, seen: dict) -> dict:
    """`{action, title, why}`. `action` is "" (leave it), "snippet" or "improve"."""
    days = (datetime.now(timezone.utc) - target["live_at"]).days
    say = lambda action, title, why: {"action": action, "title": title, "why": why}  # noqa: E731
    if days < YOUNG_DAYS:
        return say("", "Too early to judge", f"This version has been live for {days} days. Wait for {YOUNG_DAYS}.")
    if (target["options"] or {}).get("category") == blognews.CATEGORY:
        return say("", "News", "News is not updated. It loses readers as it ages.")
    clicks, shown, position = seen["clicks"], seen["shown"], seen["position"]
    if not shown:
        if days < UNSEEN_DAYS:
            return say("", "Not shown yet", f"Google has not shown it. Wait until it has been live for {UNSEEN_DAYS} days.")
        return say("improve", "Google does not show it",
                   "First check the address with \u201cURL inspection\u201d in Search Console. If the page is "
                   "indexed, the article does not stand out from others: make it more complete.")
    if seen["clicks_before"] >= 20 and clicks <= 0.6 * seen["clicks_before"]:
        return say("improve", "It is losing readers",
                   f"{clicks} visits in 28 days, after {seen['clicks_before']} in the 28 before. Bring it up to date.")
    rate = clicks / shown
    if position <= 10 and shown >= 200 and rate < (0.05 if position <= 3 else 0.015):
        return say("snippet", "Seen, but not opened",
                   f"Shown {shown:,} times at position {position:.0f} and opened by {rate:.1%}. Improve the title "
                   "and the description.")
    if 8 < position <= 30 and shown >= 100:
        return say("improve", "Close to the first page" if position > 10 else "Low on the first page",
                   f"Shown {shown:,} times at position {position:.0f}. Answer the searches it does not cover yet.")
    return say("", "Doing its work" if clicks else "Little demand yet", "Nothing to change now.")


def results(org: int | None = None) -> list[dict]:
    """Every live article with its numbers and advice, those that need something first."""
    out = []
    for target in blog.live_articles(org):
        slug = (target["options"] or {}).get("slug") or ""
        seen = numbers(slug)
        out.append({"target": target, "slug": slug, "seen": seen, "advice": advise(target, seen)})
    return sorted(out, key=lambda r: (not r["advice"]["action"], -r["seen"]["shown"]))


def announce() -> None:
    """Tell the reviewers about new advice, once for each version of an article."""
    from . import notify, publishing
    for row in results():
        action, target = row["advice"]["action"], row["target"]
        if not action or q("SELECT 1 FROM blog_requests WHERE revises = %s AND status IN ('queued','writing')",
                           (blog.root_of(target),)):
            continue
        try:
            notify.notify(sorted(publishing._reviewer_ids(target["org_id"])), category="content",
                          kind="blog_advice", title=f"{row['advice']['title']}: {target['title'][:60]}",
                          body=row["advice"]["why"], link=f"/admin/pipeline/blog/{target['id']}",
                          dedupe_key=f"blog_advice:{target['id']}:{action}", org_id=target["org_id"])
        except Exception:  # noqa: BLE001 -- the advice is on the page either way
            log.exception("blog advice notification failed for target %s", target["id"])
