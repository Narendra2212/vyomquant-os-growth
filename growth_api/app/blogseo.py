"""What an article needs so that a search engine can place it, as a list a reviewer can read.

These are things a script can check. They make a page eligible to rank; none of them makes it rank.
That depends on whether the article is better than the ones already there, on the site's reputation
and on time. So a missing point is given to the writer to fix and shown to the reviewer, and it never
stops an approval.
"""
from __future__ import annotations

import re

from . import blognews, blogfigures, compliance

QUESTIONS = "Common questions"
_STOP = {"a", "an", "the", "of", "in", "on", "to", "for", "and", "or", "is", "are", "do", "does", "how", "what",
         "why", "with", "your", "you", "it", "at", "by", "from", "be", "can", "i", "my", "when"}


def _stems(text: str) -> set[str]:
    return {re.sub(r"(?:ing|es|s)$", "", w) if len(w) > 4 else w
            for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP}


def has(text: str, phrase: str) -> bool:
    """Whether the words of a phrase are in the text, in any order and form."""
    wanted = _stems(phrase)
    return bool(wanted) and wanted <= _stems(text)


def headline_like(title: str, headline: str) -> bool:
    """Whether a title is most of a report's headline: four in five of its words, in any form."""
    mine, theirs = _stems(title), _stems(headline)
    return len(mine) >= 3 and len(mine & theirs) >= 0.8 * len(mine)


def word_count(body: str) -> int:
    text = re.sub(r"^ {0,3}(`{3,}|~{3,}).*?^ {0,3}\1", "", body.replace(compliance.ASCI_FULL, ""), flags=re.S | re.M)
    return sum(1 for w in blogfigures.strip(text).split() if re.search(r"\w", w))


def check(article: dict, brief: dict | None, others: set[str] | None = None) -> list[dict]:
    """`[{ok, label, fix}]`. `others` are the addresses of our live articles."""
    body, news = article["body"], article["category"] == blognews.CATEGORY
    keyword = (brief or {}).get("keyword") or ""
    out: list[dict] = []

    def add(ok, label: str, fix: str) -> None:
        out.append({"ok": bool(ok), "label": label, "fix": fix})

    if keyword:
        first = " ".join(re.sub(r"^#.*$", "", body, flags=re.M).split()[:130])
        headings = "\n".join(re.findall(r"^#{2,3} (.+)$", body, re.M))
        for where, text in (("title", article["title"]), ("search description", article["description"]),
                            ("opening", first), ("headings", headings), ("web address", article["slug"].replace("-", " "))):
            add(has(text, keyword), f"The {where} {'have' if where == 'headings' else 'has'} the search phrase",
                f"Work \u201c{keyword}\u201d naturally into the {where}.")
        times = len(re.findall(re.escape(keyword), body, re.I))
        most = max(6, word_count(body) // 100)
        add(times <= most, "The search phrase is not repeated too often",
            f"\u201c{keyword}\u201d stands {times} times in the text. Use other words for most of them.")
    add(len(article["title"]) <= 60, "The title fits in a search result",
        f"The title has {len(article['title'])} characters. Search results cut it at about 60.")
    add(110 <= len(article["description"]) <= 160, "The search description has a good length",
        f"The search description has {len(article['description'])} characters. Aim for 110 to 160.")
    words, wanted = word_count(body), 450 if news else 1500
    add(words >= wanted, f"The article is long enough ({words:,} words)",
        f"The article has {words:,} words. Cover what is missing, up to at least {wanted:,}, without filler.")
    links = set(re.findall(r"\]\((?:https://www\.vyomquant\.in)?(/[^)#\s]*)", body))
    least = 1 if news else 3
    add(len(links) >= least, "It links to our other pages",
        f"It links to {len(links)} of our pages. Link to at least {least} where it helps the reader.")
    if others and not news:
        add(any(link.startswith("/blog/") for link in links), "It links to another article",
            "Link to one of our other articles on a related subject.")
    if not news:
        section = body.split(f"## {QUESTIONS}", 1)
        add(len(section) == 2 and len(re.findall(r"^### ", section[-1], re.M)) >= 3, "It answers common questions",
            f"Add a section \u201c## {QUESTIONS}\u201d with at least three ### questions and short answers.")
    opening = blogfigures.strip(body.split("\n## ", 1)[0] if not body.lstrip().startswith("## ") else "")
    lead = sum(1 for w in opening.split() if re.search(r"\w", w))
    add(30 <= lead <= 140, "It opens with a direct answer",
        f"Open with one paragraph of 40 to 80 words before the first heading that answers the "
        f"{'news' if news else 'question'} on its own. Search engines and AI assistants quote it."
        + (f" The opening now has {lead} words." if lead else ""))
    asked = [h for h in re.findall(r"^#{2,3} (.+)$", body, re.M) if h.rstrip().endswith("?")]
    add(asked, "A heading asks a reader's question",
        "Word at least one ## heading as the question a reader would ask.")
    if news:
        copied = [x.get("title") or "" for x in article.get("sources") or [] if headline_like(
            article["title"], x.get("title") or "")]
        add(not copied, "The title is ours, not a report's headline",
            f"Write the title in our own words. It repeats the headline \u201c{copied[0]}\u201d."
            if copied else "")
    pictures = len(article.get("figures") or [])
    add(pictures >= (1 if news else 2), f"It has pictures ({pictures})", "Add pictures that explain something.")
    add(article.get("slides"), "It has slides", "Add slides with the main points.")
    return out


#: What the writer can change in the text. Pictures and slides are made from it afterwards.
def to_fix(article: dict, brief: dict | None, others: set[str] | None = None) -> list[str]:
    return [c["fix"] for c in check(article, brief, others)
            if not c["ok"] and not c["fix"].startswith(("Add pictures", "Add slides"))
            and "into the web address" not in c["fix"]]
