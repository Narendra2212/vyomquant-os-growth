"""A long article, written the way a person would: plan it, then write one section at a time.

Asked for 2,500 words at once, a model gives half of that and gets thinner towards the end. So the
outline is one call, and every section after it is a call that sees the outline and everything
written so far, which keeps the parts from repeating each other. `blogwriter` then edits the whole.
"""
from __future__ import annotations

import json
import logging
import re

from . import blog, blogresearch, blogseo

log = logging.getLogger(__name__)

SECTIONS = (4, 9)


def outline(topic: str, how: str, brief: dict) -> dict:
    from . import llm
    pages = "\n".join(f"- {path}: {about}" for path, about in blog.link_pages().items())
    return llm.complete_json(
        f"""Plan a long, complete article for the VyomQuant website blog. A reader who finishes it should not
need to search again.
Subject: {topic}
How to build it: {how}
{blogresearch.for_prompt(brief)}
- 5 to 8 sections in the order a reader needs them. Each covers something the others do not, and at
  least one covers what other articles miss. No introduction or conclusion section.
- Somewhere: one worked example with numbers that add up, one Markdown table, and one list of steps
  or checks.
- Plan where three to five of these pages help the reader. Use no other address:
{pages}

JSON keys:
title: 35 to 60 characters, with the main search phrase near the start, no brand name, no clickbait.
description: 115 to 155 characters for the search result, with the phrase, saying what the reader learns.
excerpt: one or two sentences, 80 to 250 characters, for the article list.
category: one of {', '.join(blog.GUIDE_CATEGORIES)}.
tags: 2 to 5 short lowercase tags.
sections: a list of objects with `heading` (says what the section tells the reader; use related
  search phrases where they fit), `points` (3 to 6 things it explains), `example` (the numbers it
  works with, or empty) and `links` (addresses from the list above, or empty).
questions: 4 to 6 questions people ask next that no section answers.""",
        max_tokens=4000, knowledge=topic, channel="blog", task="text")


def _part(prompt: str, topic: str, heading: str = "") -> str:
    from . import llm
    reply = llm.complete_json(prompt + "\n\nJSON key: text (Markdown, without the heading of the section).",
                              max_tokens=3000, knowledge=topic, channel="blog", task="text")
    text = str(reply.get("text") or "").strip()
    # The heading is added here. A repeated one, or one of the wrong level, would break the page.
    first = re.match(r"(#{1,6}) ([^\n]*)\n+", text)
    if first and (len(first[1]) < 3 or first[2].strip().lower() == heading.lower()):
        text = text[first.end():]
    return re.sub(r"^#{1,2} ", "### ", text, flags=re.M)


def write(topic: str, how: str, brief: dict, extra: str = "") -> dict | None:
    """The model's reply for the whole article, in the form `blog.shape` takes. None when the plan
    is not usable, and then the article is written in one go."""
    plan = outline(topic, how, brief)
    sections = [s for s in plan.get("sections") or [] if isinstance(s, dict) and str(s.get("heading") or "").strip()]
    if len(sections) < SECTIONS[0]:
        return None
    sections = sections[:SECTIONS[1]]
    questions = [" ".join(str(x).split()) for x in plan.get("questions") or [] if str(x).strip()][:6]
    rules = f"""{blog.GUIDE_RULES}
{blog.COMMON_RULES}{extra}
{blogresearch.for_prompt(brief)}
The plan of the whole article:
{json.dumps({"title": plan.get("title"), "sections": sections, "questions": questions}, ensure_ascii=False)}
"""
    head = "Write one part of an article for the VyomQuant website blog.\n" + rules
    body = _part(head + f"""
Write the opening, before the first heading: 80 to 130 words in two or three short paragraphs. Answer
the question in the first two sentences, with the phrase \u201c{brief.get('keyword') or topic}\u201d in one of
them, then say what the article covers. No heading, no greeting.""", topic)
    for n, section in enumerate(sections, 1):
        heading = " ".join(str(section["heading"]).lstrip("# ").split())
        text = _part(head + f"""
This is the article so far. Do not repeat anything in it, and keep to its example numbers.
<article>
{body}
</article>

Write section {n} of {len(sections)}, \u201c{heading}\u201d: 220 to 380 words that cover its points and work
through its example. Use ### headings only if it has clearly separate parts.""", topic, heading)
        if text:
            body += f"\n\n## {heading}\n\n{text}"
    if questions:
        text = _part(head + f"""
This is the article so far.
<article>
{body}
</article>

Write the section \u201c{blogseo.QUESTIONS}\u201d. For each of these, a ### heading with the question and an
answer of 40 to 80 words that starts with the answer itself:
{chr(10).join('- ' + x for x in questions)}""", topic, blogseo.QUESTIONS)
        body += f"\n\n## {blogseo.QUESTIONS}\n\n{text}" if text else ""
    return {**plan, "body": body}
