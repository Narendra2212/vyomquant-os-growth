"""News articles for the website: which stories qualify, what the writer may use, and what is
checked against the reports.

A news article summarises what other publishers reported, so three things differ from a guide:

- Its sources are shown and linked. They come from the news database (`sources_of`), never from the
  model, so an invented citation cannot appear.
- It needs a story that is verified or corroborated, reported by two or more independent publishers,
  and still recent. That is checked when it is written, approved and published (`story_problem`).
- A person always approves it. `blogwriter.needs_person` holds it back from automatic approval.

The reports are short feed summaries. `notes` finds what a script can: a figure that no report
contains, sentences copied from one, and facts with nobody named behind them.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from . import compliance
from .db import one, q

CATEGORY = "market-news"
#: Older than this, a story is no longer news. Counted from the latest report.
MAX_AGE_HOURS = 72
STATUSES = ("verified", "corroborated")
MAX_SOURCES = 6

#: Characters the website refuses in any short text. Mirrors UNSAFE in its schema.js.
UNSAFE = re.compile("[<>\\\\\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")
_URL = re.compile(r"https://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})(?:[/?#][\x21-\x7e]*)?")
_NUMBER = re.compile(r"(?<![\w.])[$\u20b9\u20ac\u00a3]?\d[\d,]*(?:\.\d+)?%?")


def host_of(url: str) -> str:
    """The site a report belongs to, or "" when the website would refuse the address."""
    match = _URL.fullmatch(url or "")
    if not match or len(url) > 500 or re.search(r"[<>\\]", url):
        return ""
    return match[1].lower().removeprefix("www.")


def units(text: str) -> int:
    """Length as the website counts it: UTF-16 units, so an emoji is two."""
    return len(text.encode("utf-16-le")) // 2


def source_problems(sources, news: bool = True) -> list[str]:
    """What would make the website refuse these sources. Mirrors `sourceProblems` there. A guide may
    name what it was checked against, and one page is enough for that."""
    least = 2 if news else 1
    if not isinstance(sources, list) or not least <= len(sources) <= 8:
        return ["A news article needs two to eight sources." if news
                else "An article has one to eight sources, or none."]
    found = []
    for n, source in enumerate(sources, 1):
        line = lambda key, low, high: (  # noqa: E731
            isinstance(source.get(key), str) and source[key] == source[key].strip()
            and low <= units(source[key]) <= high and not UNSAFE.search(source[key]))
        date = source.get("publishedAt")
        if not (line("publisher", 2, 60) and line("title", 5, 300) and host_of(source.get("url"))
                and ("publishedAt" not in source or _is_date(date))
                and set(source) <= {"publisher", "title", "url", "publishedAt"}):
            found.append(f"Source {n} is incomplete or has an address that is not allowed.")
    if len({host_of(s.get("url")) for s in sources} - {""}) < least:
        found.append("The sources must come from at least two different sites." if news
                     else "The source has an address that is not allowed.")
    return found


def _is_date(value) -> bool:
    try:
        return bool(re.fullmatch(r"\d{4}-\d\d-\d\d", value)) and bool(datetime.fromisoformat(value))
    except (TypeError, ValueError):
        return False


def sources_of(provenance: list[dict]) -> list[dict]:
    """The reports to show, one per publisher and site, original reporting first.

    Syndicated copies are left out: a second site printing the first one's text confirms nothing.
    """
    out, publishers, hosts = [], set(), set()
    for report in provenance:
        if report.get("publisher_relationship") == "syndicated":
            continue
        publisher = _clean(report.get("publisher") or report.get("source_name"), 60)
        host = host_of(report.get("canonical_url"))
        if len(publisher) < 2 or not host or publisher.lower() in publishers or host in hosts:
            continue
        title = _clean(report.get("title"), 300)
        # The words are another publisher's, but they appear on our page: a headline our own rules
        # forbid is replaced, and the link still leads to it.
        if len(title) < 5 or not compliance.check(title, "blog", "content").ok:
            title = "Original report"
        source = {"publisher": publisher, "title": title, "url": report["canonical_url"]}
        if report.get("published_at"):
            source["publishedAt"] = f"{report['published_at']:%Y-%m-%d}"
        out.append(source)
        publishers.add(publisher.lower())
        hosts.add(host)
        if len(out) == MAX_SOURCES:
            break
    return out


def _clean(text, limit: int) -> str:
    text = " ".join(UNSAFE.sub(" ", str(text or "")).split())
    while units(text) > limit:
        text = text[:-1].rstrip()
    return text


def get_story(story_id, org_id: int) -> dict | None:
    return one("SELECT * FROM crypto_news_stories WHERE id = %s AND org_id = %s",
               (story_id, org_id)) if story_id else None


def story_problem(story: dict | None) -> str:
    """Why this story cannot be an article now, or ""."""
    if story is None:
        return "The news story behind this article no longer exists."
    if story["status"] != "active":
        return "The news story was archived."
    if story["verification_status"] not in STATUSES:
        return (f"The news story is {story['verification_status'].replace('_', ' ')}. It has to be "
                "verified or corroborated.")
    age = datetime.now(timezone.utc) - story["latest_seen_at"]
    if age > timedelta(hours=MAX_AGE_HOURS):
        return (f"The latest report is {age.days} days old. News older than "
                f"{MAX_AGE_HOURS // 24} days is not published.")
    return ""


def publish_by(story: dict | None):
    """When this story stops qualifying for its age, or None."""
    if not story or not story.get("latest_seen_at"):
        return None
    return story["latest_seen_at"] + timedelta(hours=MAX_AGE_HOURS)


def load(story_id: int, org_id: int) -> dict:
    """The story, its sources and the text the writer may use. Raises ValueError with a reason."""
    from .crypto_news import clustering
    from .crypto_news.utils import sanitize_untrusted_for_prompt as safe

    story = get_story(story_id, org_id)
    problem = story_problem(story)
    if problem:
        raise ValueError(problem)
    provenance = clustering.story_provenance(story_id, org_id)
    sources = sources_of(provenance)
    if len(sources) < 2:
        raise ValueError("Only one independent publisher reported this story. An article needs two.")
    reports = [f"{safe(r.get('publisher') or r.get('source_name') or 'Unknown', 60)}"
               f"{', ' + format(r['published_at'], '%d %B %Y') if r.get('published_at') else ''}: "
               f"{safe(r.get('title') or '', 300)}. {safe(r.get('description') or '', 1200)}"
               for r in provenance[:10]]
    claims = [safe(str(c), 300) for c in story.get("supporting_claims") or []]
    disputed = [safe(str(c), 300) for c in story.get("contradictory_claims") or []]
    text = "\n".join([f"Story: {safe(story['primary_title'], 300)}",
                      f"Summary: {safe(story['summary'], 1200)}",
                      *(["Confirmed by our editor: " + "; ".join(claims)] if claims else []),
                      *(["Disputed: " + "; ".join(disputed)] if disputed else []),
                      *(f"Report from {r}" for r in reports)])
    return {"story": story, "sources": sources, "reports": text[:9000]}


def eligible(org_id: int, limit: int = 8) -> list[dict]:
    """Stories an article can be written from, the most relevant first, without the ones that
    already have an article or a request."""
    return q("""SELECT s.id, s.primary_title, s.summary, s.category, s.verification_status,
                       s.latest_seen_at, s.relevance_score, s.independent_source_count,
                       (SELECT array_agg(DISTINCT src.publisher)
                          FROM crypto_news_story_items si
                          JOIN crypto_news_items i ON i.id = si.item_id
                          JOIN crypto_news_sources src ON src.id = i.source_id
                         WHERE si.story_id = s.id
                           AND si.publisher_relationship <> 'syndicated') AS publishers
                  FROM crypto_news_stories s
                 WHERE s.org_id = %s AND s.status = 'active' AND s.verification_status = ANY(%s)
                   AND s.latest_seen_at > now() - make_interval(hours => %s)
                   AND s.independent_source_count >= 2
                   AND NOT EXISTS (SELECT 1 FROM social_platform_targets t
                                    WHERE t.org_id = s.org_id AND t.platform = 'blog'
                                      AND t.options->>'story_id' = s.id::text)
                   AND NOT EXISTS (SELECT 1 FROM blog_requests r
                                    WHERE r.org_id = s.org_id AND r.story_id = s.id
                                      AND r.status IN ('queued', 'writing'))
                 ORDER BY s.relevance_score DESC, s.latest_seen_at DESC LIMIT %s""",
             (org_id, list(STATUSES), MAX_AGE_HOURS, limit))


def next_story(plan: dict) -> dict | None:
    """The story a scheduled plan should write about, or None. Only one worth a page of its own."""
    from .crypto_news import config
    if not config.enabled() or not (plan.get("use_crypto_news") or config.autopilot_enabled()):
        return None
    org_id = plan["org_id"]
    for story in eligible(org_id):
        if float(story["relevance_score"]) < config.min_relevance_score():
            return None
        try:
            load(story["id"], org_id)
        except ValueError:
            continue
        return story
    return None


# ---------------------------------------------------------------------------------------------
# the article against its reports
# ---------------------------------------------------------------------------------------------

def _numbers(text: str) -> set[str]:
    """Every figure in the text, without its unit, so that $1,200 and 1200 are the same."""
    return {n.strip("$\u20b9\u20ac\u00a3%").replace(",", "").lstrip("0") or "0"
            for n in _NUMBER.findall(text)}


def unsupported(words: str, source: str) -> list[str]:
    """Figures in `words` that `source` does not contain. A small whole number without a unit
    ("three checks", "2 orders") is ordinary prose and is not looked up."""
    known = _numbers(source)
    return [n for n in dict.fromkeys(_NUMBER.findall(words))
            if not _numbers(n) <= known and not re.fullmatch(r"\d|10", n)]


def notes(words: str, sources: list[dict], reports: str) -> list[str]:
    """What the reports do not support, for the writer to fix and the reviewer to see.

    `words` is everything the reader sees except the risk notice.
    """
    found = []
    unknown = unsupported(words, reports)
    if unknown:
        found.append("These figures are in none of the reports: " + ", ".join(unknown[:8]) + ".")
    named = [s["publisher"] for s in sources if s["publisher"].lower() in words.lower()]
    if len(named) < 2:
        found.append("The text should say who reported it. It names "
                     + (f"only {named[0]}." if named else "no publisher."))
    copied = _copied(words, reports)
    if copied:
        found.append(f"Copied from a report: \u201c{copied}\u201d. Say it in our own words.")
    return found


def _copied(words: str, reports: str, run: int = 10) -> str:
    """The first ten words in a row that also stand in a report, or ""."""
    split = lambda text: re.findall(r"[^\W_]+(?:'[^\W_]+)?", text.lower())  # noqa: E731
    theirs, ours = split(reports), split(words)
    seen = {tuple(theirs[i:i + run]) for i in range(len(theirs) - run + 1)}
    return next((" ".join(ours[i:i + run]) for i in range(len(ours) - run + 1)
                 if tuple(ours[i:i + run]) in seen), "")
