"""Answer-first openings, question headings, original news titles, and the news approval deadline."""
from datetime import datetime, timedelta, timezone

from growth_api.app import blog, blognews, blogseo

LEAD = ("On 26 December 2026, The Block reported that hackers reached computers used by two Binance "
        "executives. Binance said it found no evidence of lost funds. For anyone whose rules send orders, "
        "the useful check is where trading keys have been stored.")
BODY = f"""{LEAD}

## What did Binance say?

Some text here about the statement.

## What to check

More text here about keys.
"""


def article(**kw):
    base = {"slug": "binance-staff-breach-and-api-keys", "title": "What a Binance staff breach means for keys",
            "description": "x" * 120, "excerpt": "e", "category": blognews.CATEGORY, "tags": ["binance"],
            "body": BODY, "slides": [], "figures": [],
            "sources": [{"publisher": "The Block", "title": "North Korean hackers breached two Binance "
                         "executives' computers before separate group stole $6.3 billion: WSJ"}]}
    base.update(kw)
    return base


def labels(a, ok):
    return {c["label"] for c in blogseo.check(a, None) if c["ok"] is ok}


def test_an_answer_first_article_passes_the_new_checks():
    passed = labels(article(), True)
    assert {"It opens with a direct answer", "A heading asks a reader's question",
            "The title is ours, not a report's headline"} <= passed


def test_an_article_that_opens_with_a_heading_has_no_direct_answer():
    body = BODY.replace(LEAD + "\n\n", "")
    assert "It opens with a direct answer" in labels(article(body=body), False)
    assert any("40 to 80 words" in f for f in blogseo.to_fix(article(body=body), None))


def test_no_question_heading_is_reported():
    body = BODY.replace("## What did Binance say?", "## Binance's statement")
    assert "A heading asks a reader's question" in labels(article(body=body), False)


def test_a_title_that_repeats_the_report_headline_is_reported():
    copied = article(title="Hackers breached two Binance executives' computers")
    assert "The title is ours, not a report's headline" in labels(copied, False)
    assert any("own words" in f for f in blogseo.to_fix(copied, None))


def test_headline_like():
    assert blogseo.headline_like("Coinbase CEO sees no immediate quantum threat",
                                 "Coinbase CEO sees no immediate quantum threat, accelerates security upgrades")
    assert not blogseo.headline_like("What a Binance staff breach means for keys",
                                     "North Korean hackers breached two Binance executives' computers")


def test_guides_are_not_held_to_the_news_title_rule():
    guide = article(category="backtesting", sources=[{"publisher": "x", "title": "What a Binance staff breach means for keys"}])
    assert "The title is ours, not a report's headline" not in labels(guide, False) | labels(guide, True)


def test_the_news_writer_is_told_to_open_with_an_answer_and_to_write_its_own_title():
    text = blog.prompt("A story", "", [], reports="<r>report</r>")
    assert "before the first ## heading, 40 to 80 words" in text
    assert "never a report's headline" in text
    assert "never a report's headline" not in blog.prompt("A guide", "", [])


def test_publish_by_is_three_days_after_the_latest_report():
    seen = datetime(2026, 12, 27, 7, 0, tzinfo=timezone.utc)
    assert blognews.publish_by({"latest_seen_at": seen}) == seen + timedelta(hours=72)
    assert blognews.publish_by(None) is None


def test_a_news_draft_shows_when_it_must_be_approved(monkeypatch):
    seen = datetime(2026, 12, 27, 7, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(blognews, "get_story", lambda story_id, org: {"latest_seen_at": seen})
    a = article()
    target = {"id": 9, "org_id": 1, "status": "draft", "title": a["title"], "body": a["body"],
              "options": {k: v for k, v in a.items() if k not in ("title", "body")} | {"story_id": 5}}
    html = blog.details_html(target)
    assert "approved by 30 Dec 2026, 07:00 UTC" in html
    target["status"] = "published"
    monkeypatch.setattr(blog, "one", lambda *a, **k: None)
    assert "approved by" not in blog.details_html(target)
