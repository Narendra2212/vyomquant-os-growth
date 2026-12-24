"""Writing an article properly: the kinds of article, and research, draft, edit, revise, illustrate.

One prompt gives a first draft, and a first draft is not good enough to put on the site. `write`
does what a small editorial desk does:

1. **Research** (`blogresearch`): what people search for and ask, and with web research switched on,
   facts whose sentence was found on the page they are said to come from.
2. **Draft**: a guide is planned and written section by section (`bloglong`), news in one pass from
   its reports (`blog.draft`).
3. **Edit** (`review`): the draft goes back to the model as a strict editor, who scores it and names
   the passages to fix. `notes` adds what a script can measure, `blogseo` what a search engine needs.
4. **Revise**, then edit again. The better of the two versions is kept.
5. **Pictures and slides**, made from the finished text so that they agree with it.

After publishing, `improve` writes the next version of a live article from what readers searched for
(`blogadvice`), and `blog_rules` holds what reviewers asked for once and want every time.

The editor is the same model that wrote the article, so its score is a filter and not a verdict. A
low score holds an article back from automatic approval; a high one never replaces reading it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re

from . import (auth, blog, blogfigures, bloglong, blognews, blogresearch, blogseo, blogslides, compliance,
               jobs, notify, publishing, searchconsole, social)
from .db import one, q

log = logging.getLogger(__name__)

NEWS = "news"

#: key -> (label, what it is, a subject that suits it, how to build it). `news` is separate: it
#: starts from a story and not from a subject.
TYPES: dict[str, tuple[str, str, str, str]] = {
    "explainer": (
        "Concept explained", "One idea a trader meets and half understands.",
        "What is slippage, and why is it larger on small coins?",
        "Define the idea in one sentence, show it with numbers, then say when it matters and when "
        "it does not. End with the mistake people make with it."),
    "howto": (
        "How-to guide", "Steps a reader can follow today.",
        "How to paper-trade a strategy before using real money",
        "Say what the reader will have at the end and what they need first. Then numbered steps, "
        "each with what they should see when it worked. End with what usually goes wrong."),
    "strategy": (
        "Strategy breakdown", "How a known rule works, and how it fails.",
        "How a moving-average crossover works, and the markets that break it",
        "State the exact rule, walk through one example trade, then give the conditions that suit "
        "it, the conditions that break it and what to test first. Never suggest that it makes money."),
    "backtesting": (
        "Backtesting and data", "Testing a rule without fooling yourself.",
        "Look-ahead bias: how it gets into a backtest and how to find it",
        "Name the error, show how it changes a result in a labelled example, then give the checks "
        "that find it."),
    "risk": (
        "Risk and position sizing", "What limits a loss, and what does not.",
        "How to size a position from the most you accept to lose",
        "Show the arithmetic step by step with example numbers, then the cases where the "
        "calculation breaks: gaps, fees, several positions at once."),
    "comparison": (
        "Comparison", "Two approaches side by side.",
        "Spot or futures for an automated strategy: what changes",
        "Open with who should choose which. Include one Markdown table. Be fair to both, and "
        "compare ideas or methods, never named companies."),
    "market": (
        "How markets work", "The mechanics of exchanges and orders.",
        "How funding rates work on perpetual futures",
        "Explain who pays whom and why, with a labelled example, then what it means for a rule "
        "that runs unattended. Say what differs between exchanges."),
    "product": (
        "Product tutorial", "One task done in VyomQuant.",
        "Build your first strategy without code, from blocks to backtest",
        "Use only the product facts you were given. Describe the task and the reasoning, and do not "
        "invent the name or place of a button."),
    "checklist": (
        "Checklist", "Things to verify, in order.",
        "Before a bot goes live: a checklist",
        "Five to nine checks in the order to do them. For each: what to look at, what is fine, and "
        "what to do when it is not."),
}
NEWS_TYPE = ("News explained", "What was reported, and what it changes for automated traders.")

#: What the website does not publish, whoever writes it. Shown on the Blog page.
NOT_PUBLISHED = (
    "Trade signals, price predictions, or advice to buy or sell",
    "Any profit, return or win-rate claim, for VyomQuant or a strategy",
    "Customer stories, test results or statistics nobody can show the source of",
    "News that only one publisher reported, or that is older than three days",
)

MIN_SCORE = 8
MAX_RULES = 20
#: A revision that is shorter than this part of the text it replaces has lost something.
KEEP = 0.75
_SCORES = {"accuracy": "Is everything stated correct, and is anything doubtful said as doubtful?",
           "usefulness": "Does it answer the title, with something the reader can use?",
           "clarity": "Would a trader who does not program follow every paragraph the first time?",
           "depth": "Does it say more than the first page of search results already says?",
           "structure": "Does each heading earn its place, with nothing repeated?"}

_FILLER = re.compile(
    r"\b(in today'?s (?:fast[- ]paced|digital|ever)|ever[- ](?:evolving|changing)|it(?:'s| is) "
    r"(?:important|worth|crucial) (?:to note|noting|to remember)|delve|game[- ]?chang\w+|"
    r"unlock (?:the|your)|navigat(?:e|ing) the (?:world|complex\w*|landscape)|in conclusion|"
    r"dive (?:in|deep)|let'?s explore|cutting[- ]edge|seamless(?:ly)?|look no further)\b", re.I)


def label_of(article_type: str) -> str:
    return (NEWS_TYPE if article_type == NEWS else TYPES.get(article_type, ("Article",)))[0]


# ---------------------------------------------------------------------------------------------
# editing
# ---------------------------------------------------------------------------------------------

def fingerprint(article: dict) -> str:
    """Identifies the words that were reviewed, so an edit afterwards shows as unreviewed."""
    seen = [article[k] for k in ("title", "description", "excerpt", "body")]
    # Sorted, because the database does not keep the order of a slide's fields.
    figures = [article["figures"]] if article.get("figures") else []
    text = json.dumps([*seen, article.get("slides") or [], *figures], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _public_words(article: dict) -> str:
    body = blogfigures.strip(article["body"].replace(compliance.ASCI_FULL, ""))
    return "\n".join([article["title"], article["description"], article["excerpt"], body,
                      blogslides.words(article.get("slides")), blogfigures.words(article.get("figures"))])


def rules(org: int | None = None) -> list[dict]:
    """What reviewers told the writer to keep to in every article."""
    return q("SELECT * FROM blog_rules WHERE org_id = %s ORDER BY id LIMIT %s", (org or blog.org_id(), MAX_RULES))


def add_rule(org: int, user_id: int, text: str) -> str:
    """Remember one rule. Returns why not, or ""."""
    rule = " ".join(text.split())[:300]
    if len(rule) < 8:
        return "Write the rule as a full sentence."
    if len(rules(org)) >= MAX_RULES:
        return f"There are {MAX_RULES} rules already. Remove one first: a writer cannot keep to more."
    if rule.lower() not in {r["rule"].lower() for r in rules(org)}:
        q("INSERT INTO blog_rules (org_id, rule, created_by) VALUES (%s,%s,%s)", (org, rule, user_id))
    return ""


def _rules_prompt() -> str:
    kept = rules()
    return ("\nOur reviewers ask for this in every article:\n" + "\n".join(f"- {r['rule']}" for r in kept)
            if kept else "")


def notes(article: dict, news: dict | None = None) -> list[str]:
    """Weaknesses a script can find. None of them stops approval; the reviewer sees them."""
    found = []
    prose = re.sub(r"^ {0,3}(`{3,}|~{3,}).*?^ {0,3}\1", "", article["body"].replace(
        compliance.ASCI_FULL, ""), flags=re.S | re.M)
    filler = list(dict.fromkeys(m[0].lower() for m in _FILLER.finditer(_public_words(article))))
    if filler:
        found.append("Filler to cut: " + ", ".join(f"\u201c{f}\u201d" for f in filler[:5]) + ".")
    paragraphs = [p for p in re.split(r"\n\s*\n", prose)
                  if p.strip() and not re.match(r"\s*(#|[-*+] |\d+[.)] |\||>)", p)]
    if any(len(p.split()) > 110 for p in paragraphs):
        found.append("A paragraph is over 110 words. Split it.")
    sentences = [s for p in paragraphs for s in re.split(r"(?<=[.!?])\s+", p) if s.strip()]
    if sentences and sum(len(s.split()) for s in sentences) / len(sentences) > 24:
        found.append("The sentences average more than 24 words. Shorten them.")
    if re.search(r"^## +(introduction|conclusion|summary|overview|final thoughts)\W*$", prose,
                 re.I | re.M):
        found.append("A heading says nothing about its section, such as Introduction or Conclusion.")
    if not re.search(r"\]\((?:https://www\.vyomquant\.in)?/", prose):
        found.append("There is no link to a page of ours.")
    if news:
        found += blognews.notes(_public_words(article), news["sources"], news["reports"])
    return found


def review(article: dict, article_type: str, news: dict | None = None, brief: dict | None = None) -> dict:
    """The editor's verdict: `{score, scores, changes, notes, of}`.

    `score` is the average, or the accuracy score if that is lower. It is None when the model gave no
    usable verdict, which counts as not reviewed.
    """
    from . import llm
    verdict = {"score": None, "scores": {}, "changes": [], "notes": notes(article, news),
               "of": fingerprint(article)}
    questions = "\n".join(f"- {key}: {question}" for key, question in _SCORES.items())
    reports = (f"\nEvery fact has to come from these reports. A fact, figure or quotation that is not "
               f"in them is an accuracy failure.\n<reports>\n{news['reports']}\n</reports>\n"
               if news else "")
    try:
        reply = llm.complete_json(
            f"""You are the editor of a trading publication that readers trust because it is never
wrong and never wastes their time. Review this article before it is published. Do not be polite:
most first drafts deserve 5 to 7, and 9 means you would change nothing that matters.

Kind of article: {label_of(article_type)}
Score each from 1 to 10:
{questions}
Check every calculation yourself. Check each statement about VyomQuant against the product facts you
were given; anything beyond them is an accuracy failure. A statement credited to a publisher has to
match the checked facts. A question in the research that the article leaves unanswered is a change to
ask for.{_rules_prompt()}
{reports}{blogresearch.for_prompt(brief)}
<article>
Title: {article['title']}
Description: {article['description']}
Excerpt: {article['excerpt']}

{blogfigures.strip(article['body'])}
</article>

JSON keys:
scores: an object with {", ".join(_SCORES)}.
changes: up to 8 objects, the most serious first, each with `where` (a few words copied from the
article), `problem` and `fix`. Empty if you would change nothing.""",
            max_tokens=3500, knowledge=article["title"], channel="blog", task="text")
        scores = {k: max(1, min(10, int(float(reply["scores"][k])))) for k in _SCORES}
        changes = [{k: " ".join(str(c.get(k) or "").split())[:400] for k in ("where", "problem", "fix")}
                   for c in reply.get("changes") or [] if isinstance(c, dict) and c.get("problem")]
    except Exception:  # noqa: BLE001 -- the article is worth keeping without its score
        log.exception("blog review failed for %r", article["title"][:80])
        return verdict
    verdict["scores"] = scores
    verdict["score"] = min(round(sum(scores.values()) / len(scores), 1), scores["accuracy"])
    verdict["changes"] = changes[:8]
    return verdict


def _revise(drafted: dict, verdict: dict, wrong: list[str], article_type: str,
            news: dict | None, instruction: str = "", brief: dict | None = None) -> dict | None:
    """The article with the editor's changes made, or None when the model returned nothing."""
    from . import llm
    article = blog.article_of(drafted)
    article["body"] = blogfigures.strip(article["body"])
    asked = [*([f"The person reviewing it asks: {instruction[:2000]}"] if instruction else []),
             *(f"\u201c{c['where']}\u201d: {c['problem']} {c['fix']}" for c in verdict["changes"]),
             *verdict["notes"], *wrong]
    extra = f"\nKind of article: {label_of(article_type)}." + (
        " " + TYPES[article_type][3] if article_type in TYPES else "")
    extra += _rules_prompt() + blogresearch.for_prompt(brief)
    reply = llm.complete_json(
        blog.prompt(article["title"], extra, [], news["reports"] if news else "")
        + "\n\nThis is the current version. Return the whole article again with every change below "
          "made and everything that is good left as it is.\n<article>\n"
        + json.dumps({k: article[k] for k in ("title", "description", "excerpt", "tags", "body")},
                     ensure_ascii=False).replace(compliance.ASCI_FULL, "")
        + "\n</article>\nChanges:\n- " + "\n- ".join(asked),
        max_tokens=10_000, knowledge=article["title"], channel="blog", task="text")
    revised = blog.shape(reply, news)
    return revised if revised["body"] else None


# ---------------------------------------------------------------------------------------------
# slides
# ---------------------------------------------------------------------------------------------

def slides_for(article: dict, news: dict | None = None) -> list[dict]:
    """Slides from the finished article, or none when two tries gave nothing usable. An article
    without slides is still a good page, so this never fails it."""
    from . import llm
    wrong: list[str] = []
    for _ in range(2):
        try:
            reply = llm.complete_json(
                f"""Turn this article into 5 to 7 slides that stand above it on the page. Somebody who
reads only the slides should learn the main points and want the detail below.
{blogslides.SPEC}
- Slide 1 says what the reader will learn or what happened, as a statement and not a teaser.
- One idea per slide, in the order of the article. Vary the form: use `value`, `items` and `columns`
  where they fit.
- Use only what the article says. Keep "example" beside an example figure.
- No promises, no advice to buy or sell, no "swipe", no call to action, no Markdown, no < or >.
{"Your previous slides were refused: " + " ".join(wrong) if wrong else ""}
<article>
{article['title']}

{blogfigures.strip(article['body'].replace(compliance.ASCI_FULL, ''))}
</article>

JSON key: slides (a list).""", max_tokens=2500, task="carousel")
        except Exception:  # noqa: BLE001
            log.exception("blog slides failed for %r", article["title"][:80])
            return []
        slides = blogslides.tidy(reply.get("slides"))
        text = blogslides.words(slides)
        wrong = blogslides.problems(slides) + [
            f"Do not write \u201c{hit['match']}\u201d."
            for hit in compliance.check(text, "blog", "content").blocking]
        extra = blognews.unsupported(text, f"{article['title']} {article['body']}")
        if extra:
            wrong.append("These figures are not in the article: " + ", ".join(extra[:6]) + ".")
        if not wrong:
            return slides
    return []


# ---------------------------------------------------------------------------------------------
# the whole job
# ---------------------------------------------------------------------------------------------

def write(article_type: str, topic: str, instruction: str = "", *, news: dict | None = None,
          slides: bool = True) -> dict:
    """Research, draft, edit, revise and illustrate. Returns `{title, body, options}` with the
    research and the review in `options`."""
    how = TYPES[article_type][3] if article_type in TYPES else ""
    instruction = f"{instruction}{_rules_prompt()}".strip()
    if news:
        return _finish(blog.draft(topic, None, instruction, news=news), article_type, news, slides)
    brief = blogresearch.research(topic, label_of(article_type), searchconsole.site_queries(topic))
    extra = f"\nEditor's instruction: {instruction[:4000]}" if instruction else ""
    reply = None
    try:
        reply = bloglong.write(topic, how, brief, extra)
    except Exception:  # noqa: BLE001 -- one pass is shorter, and better than nothing
        log.exception("the long version of %r failed", topic[:80])
    drafted = blog.shape(reply) if reply else None
    if drafted is None or blogseo.word_count(drafted["body"]) < blog.MIN_WORDS:
        drafted = blog.draft(topic, None, " ".join(filter(None, [how, instruction])),
                             research=blogresearch.for_prompt(brief))
    return _finish(drafted, article_type, None, slides, brief=brief)


def rewrite(target: dict, instruction: str, *, slides: bool = True, brief: dict | None = None) -> dict:
    """A new version of a filed article, made as the reviewer asked. It keeps its web address."""
    options = target.get("options") or {}
    article_type = str(options.get("article_type") or "explainer")
    news = blognews.load(int(options["story_id"]), target["org_id"]) if options.get("story_id") \
        else None
    brief = brief or options.get("brief")
    verdict = options.get("review") or {}
    current = {"title": target["title"], "body": target["body"], "options": options}
    stale = verdict.get("of") != fingerprint(blog.article_of(current))
    verdict = {"changes": [] if stale else verdict.get("changes") or [],
               "notes": notes(blog.article_of(current), news)}
    revised = _revise(current, verdict, blog.problems(blog.article_of(current)), article_type, news,
                      instruction, brief)
    if revised is None:
        raise ValueError("The model returned an empty article.")
    done = _finish(revised, article_type, news, slides, rounds=1, brief=brief)
    for key in ("slug", "revises", "revision"):
        if options.get(key):
            done["options"][key] = options[key]
    return done


def improve(target: dict, queries: list[dict], snippet: bool) -> dict:
    """The next version of a live article, from what people searched when they were shown it.

    `snippet` changes only what the search result shows: the title and the description.
    """
    options = dict(target.get("options") or {})
    said = "; ".join(f"\u201c{x['query']}\u201d (shown {x['impressions']} times, opened {x['clicks']})"
                     for x in queries[:15])
    if snippet:
        written = _snippet(target, options, said)
    else:
        brief = blogresearch.research(target["title"], label_of(str(options.get("article_type"))),
                                      [x["query"] for x in queries])
        old = options.get("brief") or {}
        if old.get("keyword"):
            brief["keyword"] = old["keyword"]
        instruction = ("This article is on the website. Make it the most complete answer to its question. "
                       "Bring anything outdated up to date, answer what the research lists and the text does "
                       "not, and keep every passage that is still right.")
        instruction += f" People were shown it for these searches; answer the ones it does not: {said}." if said else ""
        least = KEEP * blogseo.word_count(target["body"])
        written = rewrite(target, instruction, brief=brief)
        if blogseo.word_count(written["body"]) < least:
            written = rewrite(target, instruction + " Your last version left out much of the article. "
                              "Return the whole of it, with every section.", brief=brief)
        if blogseo.word_count(written["body"]) < least:
            raise ValueError("The new version left out much of the article, so it was not kept.")
    written["options"].update(slug=options["slug"], revises=blog.root_of(target))
    return written


def _snippet(target: dict, options: dict, said: str) -> dict:
    from . import llm
    article = blog.article_of(target)
    wrong: list[str] = []
    for _ in range(2):
        reply = llm.complete_json(
            f"""People are shown this article in search results and few open it. Write a better title and
description for the search result. Say exactly what the article gives, in the words people search with.
Promise nothing it does not contain. No clickbait, no brand name.{_rules_prompt()}
{"These were refused: " + " ".join(wrong) if wrong else ""}
Title now: {article['title']}
Description now: {article['description']}
Searches: {said or 'unknown'}
<article>
{blogfigures.strip(article['body'])[:12000]}
</article>

JSON keys: title (35 to 60 characters), description (115 to 155 characters), excerpt (80 to 250
characters, for the article list).""", max_tokens=1200, knowledge=article["title"], channel="blog", task="text")
        line = lambda key: " ".join(str(reply.get(key) or article[key]).split())  # noqa: B023,E731
        new = {**options, "description": line("description"), "excerpt": line("excerpt")}
        written = {"title": line("title"), "body": target["body"], "options": new}
        wrong = blog.problems(blog.article_of(written))
        if not wrong and (written["title"], new["description"]) != (article["title"], article["description"]):
            break
        wrong = wrong or ["They are the same as now."]
    else:
        raise ValueError("No better title was found. " + " ".join(wrong))
    # The text was reviewed before and did not change, so its score stands for the new version.
    if (new.get("review") or {}).get("of") == fingerprint(article):
        new["review"] = {**new["review"], "of": fingerprint(blog.article_of(written))}
    return written


def _finish(drafted: dict, article_type: str, news: dict | None, slides: bool,
            rounds: int = 2, brief: dict | None = None) -> dict:
    live = {path for path in blog.link_pages() if path.startswith("/blog/")}
    best = None
    for round_ in range(rounds):
        article = blog.article_of(drafted)
        wrong = blog.problems(article)
        verdict = review(article, article_type, news, brief)
        missing = blogseo.to_fix(article, brief, live)
        # A rule of the website first, then the score, then what a script found.
        rank = (-len(wrong), verdict["score"] or 0, -len(verdict["notes"]) - len(missing))
        if best is None or rank > best[0]:
            best = (rank, drafted, verdict)
        done = not wrong and not verdict["notes"] and not verdict["changes"] and not missing \
            and (verdict["score"] or 0) >= MIN_SCORE
        if done or round_ == rounds - 1:
            break
        try:
            revised = _revise(drafted, verdict, [*wrong, *missing], article_type, news, brief=brief)
        except Exception:  # noqa: BLE001 -- the draft in hand is still good
            log.exception("blog revision failed for %r", article["title"][:80])
            break
        if revised is None or blogseo.word_count(revised["body"]) < KEEP * min(
                blogseo.word_count(drafted["body"]), blog.MAX_WORDS):
            break
        drafted = revised
    _, drafted, verdict = best
    options = drafted["options"]
    options["article_type"] = article_type
    if brief:
        options["brief"] = brief
        used = blogresearch.sources_used(brief, drafted["body"])
        if used:
            options["sources"] = used
    figures, body = blogfigures.make(
        drafted["title"], drafted["body"], count="one or two" if news else "three to five",
        facts=(brief or {}).get("facts"), sources=[] if news else options.get("sources"))
    if figures:
        options["figures"], drafted["body"] = figures, body
    else:
        verdict["notes"].append("No usable pictures were made. Add them in the editor, ask for a new "
                                "version, or publish without.")
    if slides:
        made = slides_for(blog.article_of(drafted), news)
        if made:
            options["slides"] = made
        else:
            verdict["notes"].append("No usable slides were written. Add them in the editor, ask for "
                                    "a new version, or publish without.")
    article = blog.article_of(drafted)
    if news:
        verdict["notes"] = [*notes(article, news),
                            *(n for n in verdict["notes"] if n.startswith("No usable"))]
    verdict["of"] = fingerprint(article)
    options["review"] = verdict
    return drafted


def needs_person(target: dict) -> str:
    """Why this article may not be approved automatically, or ""."""
    options = target.get("options") or {}
    article = blog.article_of(target)
    if article["category"] == blognews.CATEGORY or options.get("story_id"):
        return "News is always approved by a person."
    verdict = options.get("review") or {}
    if verdict.get("score") is None or verdict.get("of") != fingerprint(article):
        return "The article has no editor's score."
    if verdict["score"] < MIN_SCORE:
        return f"The editor scored it {verdict['score']:g} of 10, and {MIN_SCORE} is needed."
    if verdict.get("notes"):
        return "The checks found: " + " ".join(verdict["notes"])
    return ""


# ---------------------------------------------------------------------------------------------
# ideas and requests
# ---------------------------------------------------------------------------------------------

def suggest(org: int, user_id: int | None, count: int = 8) -> int:
    """Put new subjects on the ideas list, spread over the kinds of article."""
    from . import llm
    known = blog.known_titles() + [r["topic"] for r in q(
        """SELECT topic FROM blog_requests WHERE org_id = %s ORDER BY id DESC LIMIT 60""", (org,))]
    kinds = "\n".join(f"- {key}: {t[0]}. {t[1]} For example: {t[2]}" for key, t in TYPES.items())
    searched = searchconsole.site_queries()
    found = ("\nPeople are already shown our site for these searches. Prefer a subject that answers one of "
             f"them and has no article yet: {json.dumps(searched, ensure_ascii=False)}" if searched else "")
    reply = llm.complete_json(
        f"""Propose {count} subjects for the blog of VyomQuant, an algorithmic crypto trading platform.
Each is one specific question that somebody who tests or automates trading rules types into a search
engine, and that established knowledge answers without current prices, news or statistics. Prefer a
narrow question that can be answered completely over a broad one that cannot. Use at least five
different kinds:
{kinds}
These exist, so propose clearly different questions: {json.dumps(known, ensure_ascii=False)}{found}

JSON key: ideas, a list of objects with `type` (a key from the list), `topic` (the question, one
sentence, no hype, no return claims) and `why` (who searches for it and what they need, one
sentence).""", max_tokens=2500, knowledge="blog education backtesting risk automation")
    seen = {k.strip().lower() for k in known if k}
    added = 0
    for idea in reply.get("ideas") or []:
        if not isinstance(idea, dict):
            continue
        topic = " ".join(str(idea.get("topic") or "").split())[:300]
        if len(topic) < 10 or topic.lower() in seen or added == count \
                or not compliance.check(topic, "internal", kind="internal").ok:
            continue
        kind = str(idea.get("type"))
        q("""INSERT INTO blog_requests (org_id, article_type, topic, notes, created_by)
             VALUES (%s,%s,%s,%s,%s)""",
          (org, kind if kind in TYPES else "explainer", topic,
           " ".join(str(idea.get("why") or "").split())[:500], user_id))
        seen.add(topic.lower())
        added += 1
    if not added:
        raise ValueError("The model proposed nothing new.")
    return added


def next_subject(plan: dict) -> dict:
    """What a scheduled plan writes next: `{type, topic, notes, request_id}`.

    The plan's own topics first, then the ideas list, then a subject the model proposes. An idea is
    marked as being written; `settle` says how it ended.
    """
    topic = blog.plan_topic(plan)
    if topic:
        return {"type": "explainer", "topic": topic, "notes": "", "request_id": None}
    idea = one("""UPDATE blog_requests SET status = 'writing', updated_at = now()
                   WHERE id = (SELECT id FROM blog_requests
                                WHERE org_id = %s AND status = 'idea' AND story_id IS NULL
                                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *""",
               (plan["org_id"],))
    if idea:
        return {"type": idea["article_type"], "topic": idea["topic"], "notes": idea["notes"],
                "request_id": idea["id"]}
    return {"type": "explainer", "topic": blog.pick_topic(plan), "notes": "", "request_id": None}


def settle(request_id: int | None, item_id: int | None) -> None:
    """An idea taken by a plan became this item, or goes back on the list."""
    if request_id is None:
        return
    target = one("""SELECT id FROM social_platform_targets
                     WHERE item_id = %s AND platform = 'blog'""", (item_id,)) if item_id else None
    q("UPDATE blog_requests SET status = %s, target_id = %s, updated_at = now() WHERE id = %s",
      ("done" if target else "idea", target["id"] if target else None, request_id))


def request(org: int, user_id: int, article_type: str, topic: str, notes_: str = "", *,
            slides: bool = True, story_id: int | None = None, target_id: int | None = None,
            revises: int | None = None, only_snippet: bool = False) -> dict:
    """Record a request and queue the writing. `target_id` rewrites an article that is not published,
    `revises` writes the next version of one that is live."""
    row = one("""INSERT INTO blog_requests (org_id, article_type, topic, notes, with_slides, story_id,
                                            target_id, revises, only_snippet, status, created_by)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s) RETURNING *""",
              (org, article_type, topic[:300], notes_[:3000], slides, story_id, target_id, revises,
               only_snippet, user_id))
    enqueue(row)
    return row


def enqueue(row: dict) -> None:
    jobs.enqueue("blog_write", {"request_id": row["id"]}, org_id=row["org_id"], max_attempts=2)


def destination(org: int) -> dict | None:
    """The website, when it is connected and may be posted to."""
    return next((d for d in social.list_destinations(org) if d["platform"] == "blog"
                 and d["status"] in social.PUBLISHABLE_STATUS), None)


@jobs.handler("blog_write")
def write_job(job: dict) -> dict:
    row = one("""UPDATE blog_requests SET status = 'writing', detail = '', updated_at = now()
                  WHERE id = %s AND status IN ('queued', 'writing') RETURNING *""",
              (int(job["payload"]["request_id"]),))
    if row is None:
        return {"skipped": "the request is gone or was already handled"}
    try:
        target_id = _improve_row(row) if row["revises"] else \
            _rewrite_row(row) if row["target_id"] else _write_row(row)
    except Exception as exc:  # noqa: BLE001 -- recorded on the page, where the person is waiting
        expected = isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError)
        if expected or (job.get("attempts") or 1) >= (job.get("max_attempts") or 2):
            reason = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
            q("""UPDATE blog_requests SET status = 'failed', detail = %s, updated_at = now()
                  WHERE id = %s""", (str(reason)[:500], row["id"]))
            log.warning("blog request %s failed: %s", row["id"], reason)
            return {"failed": str(reason)[:200]}
        raise
    q("""UPDATE blog_requests SET status = 'done', target_id = %s, updated_at = now()
          WHERE id = %s""", (target_id, row["id"]))
    return {"target_id": target_id}


def _actor(row: dict) -> dict:
    user = one("""SELECT id, email, name, role, org_id FROM users
                   WHERE id = %s AND org_id = %s AND active""", (row["created_by"], row["org_id"]))
    if user is None:
        raise ValueError("The person who asked for this article has no account any more.")
    return user


def _website(org: int) -> dict:
    dest = destination(org)
    if dest is None:
        raise ValueError("The website is not connected. Finish the set-up at the top of this page.")
    return dest


def _write_row(row: dict) -> int:
    user, dest = _actor(row), _website(row["org_id"])
    news = blognews.load(row["story_id"], row["org_id"]) if row["article_type"] == NEWS else None
    written = write(row["article_type"], row["topic"], row["notes"], news=news,
                    slides=row["with_slides"])
    return _file(row, user, dest, written, "Article to review",
                 "AI-written on the Blog page and not edited by a person. Read it before approving.")


def _improve_row(row: dict) -> int:
    """File the next version of a live article. It is approved and published like any other."""
    user, dest = _actor(row), _website(row["org_id"])
    root = row["revises"]
    live = next((t for t in blog.live_articles(row["org_id"]) if blog.root_of(t) == root), None)
    if live is None:
        raise ValueError("The article is not on the website any more.")
    if open_version(root):
        raise ValueError("A new version of this article is already waiting for approval.")
    slug = (live["options"] or {}).get("slug") or ""
    written = improve(live, searchconsole.queries_of(slug), row["only_snippet"])
    last = one("""SELECT max(coalesce((options->>'revision')::int, 1)) AS n FROM social_platform_targets
                   WHERE platform = 'blog' AND coalesce((options->>'revises')::bigint, id) = %s""", (root,))
    written["options"]["revision"] = last["n"] + 1
    return _file(row, user, dest, written, "New version to review",
                 "A new version of an article that is live, written by AI and not edited by a person.")


def open_version(root: int) -> dict | None:
    """The version of this article that is on its way: filed, approved, or not on the website yet."""
    return one("""SELECT t.id FROM social_platform_targets t
                    LEFT JOIN social_platform_post_data p ON p.target_id = t.id AND p.sequence = 0
                   WHERE t.platform = 'blog' AND (t.options->>'revises')::bigint = %s
                     AND t.status <> 'cancelled'
                     AND NOT (t.status = 'published' AND p.response_metadata->>'live_at' IS NOT NULL)
                   ORDER BY t.id DESC LIMIT 1""", (root,))


def _file(row: dict, user: dict, dest: dict, written: dict, told: str, note: str) -> int:
    prior = auth.CURRENT_USER.get()
    auth.CURRENT_USER.set(user)
    try:
        item = publishing.create_item(
            org_id=row["org_id"], creator=user, title=written["title"] or row["topic"],
            body=written["body"], platforms=[],
            destinations=[{"destination_id": dest["id"], "platform": "blog", **written}],
            note=note)
    finally:
        auth.CURRENT_USER.set(prior)
    target = one("SELECT id FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    _tell(row, target["id"], f"{told}: {written['title'][:70]}")
    return target["id"]


def _rewrite_row(row: dict) -> int:
    user = _actor(row)
    target = one("SELECT * FROM social_platform_targets WHERE id = %s AND org_id = %s",
                 (row["target_id"], row["org_id"]))
    if target is None:
        raise ValueError("The article no longer exists.")
    before = target["updated_at"]
    written = rewrite(target, row["notes"], slides=row["with_slides"])
    now = one("SELECT updated_at FROM social_platform_targets WHERE id = %s", (target["id"],))
    if now is None or now["updated_at"] != before:
        # Somebody edited or approved it while the model was writing. Their words win.
        raise ValueError("The article was changed while the new version was being written, so the "
                         "new version was not used. Ask again.")
    store(target, user, written)
    _tell(row, target["id"], f"New version to review: {written['title'][:70]}")
    return target["id"]


def store(target: dict, user: dict, written: dict) -> dict:
    """Save a new version of a filed article.

    The gate reads the item's shared text, which for an article filed on its own is a copy of the
    first version. It is replaced too, or a word that was edited out would block approval for ever.
    """
    result = publishing.edit_target(target["id"], user, title=written["title"],
                                    body=written["body"], tags=blog.tags_of(written),
                                    options=written["options"])
    if len(publishing.targets_of(target["item_id"])) == 1:
        publishing.recheck_compliance(target["item_id"], user, body=written["body"])
    return result


def _tell(row: dict, target_id: int, title: str) -> None:
    try:
        notify.notify(sorted(publishing._reviewer_ids(row["org_id"])), category="content",
                      kind="blog_draft", title=title, body=label_of(row["article_type"]),
                      link=f"/admin/pipeline/blog/{target_id}", org_id=row["org_id"])
    except Exception:  # noqa: BLE001 -- a missed notification must not lose the article
        log.exception("blog notification failed for request %s", row["id"])
