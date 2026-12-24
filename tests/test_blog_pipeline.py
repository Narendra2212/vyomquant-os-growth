"""The Blog page and the writing behind it: slides, editing, news, and what a person must decide."""
import copy
import secrets

import pytest
from fastapi.testclient import TestClient

from growth_api.app import (auth, autopilot, blog, blognews, blogslides, blogwriter, compliance,
                            jobs, llm, main, nav, publishing)
from growth_api.app.db import one, q
from tests import _news_cleanup
from tests.test_blog import (APPROVING, BODY, OPTIONS, FIGURE_REPLY, TITLE, article, dest, file, model_reply,  # noqa: F401
                             on, owner, reply)
from tests.test_news_led_content import make_story
from tests.test_social_meta import clean, migrated, user  # noqa: F401

SLIDES = [{"title": "Every trade has a price", "value": "0.2%", "text": "Paid in and out."},
          {"title": "Three parts", "items": ["The fee tier", "The spread", "Slippage"]},
          {"title": "Two tests", "columns": [{"title": "Without", "items": ["Looks good"]},
                                             {"title": "With", "items": ["Is true", "Is lower"]}]}]
SOURCES = [{"publisher": "CoinDesk", "title": "Exchange pauses withdrawals",
            "url": "https://www.coindesk.com/a", "publishedAt": "2026-12-21"},
           {"publisher": "The Block", "title": "A pause at an exchange",
            "url": "https://www.theblock.co/b"}]
SENTENCE = ("An exchange that stops withdrawals still shows a balance, so a rule that only reads "
            "the balance does not notice the change. ")
NEWS_BODY = ("CoinDesk and The Block reported that an exchange stopped withdrawals.\n\n"
             "## What was reported\n\n" + "\n\n".join([SENTENCE * 3] * 4)
             + "\n\n## What an automated rule should check\n\n" + "\n\n".join([SENTENCE * 3] * 4)
             + "\n\nRead about [risk limits](/features/risk-management).")
LINK = next(p for p in blog.LINK_PAGES if p.startswith("/"))
NEWS_BODY = NEWS_BODY.replace("/features/risk-management", LINK)


@pytest.fixture(autouse=True)
def tidy(migrated, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XAI_API_KEY", "test")
    monkeypatch.setenv("CRYPTO_NEWS_ENABLED", "true")
    q("DELETE FROM blog_requests")
    yield
    q("DELETE FROM blog_requests")
    _news_cleanup.purge([1])


def client_for(someone):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), someone["id"]))
    client = TestClient(main.app, follow_redirects=False)
    client.cookies.set(auth.SESSION_COOKIE, token)
    client.headers["origin"] = "http://testserver"
    return client


def run_job(kind="blog_write"):
    row = one("SELECT * FROM jobs WHERE kind = %s AND status = 'queued' ORDER BY id DESC", (kind,))
    q("UPDATE jobs SET status = 'done' WHERE id = %s", (row["id"],))
    return {"blog_write": blogwriter.write_job,
            "publish_target": lambda j: publishing.publish_target(j["payload"]["target_id"])}[kind](row)


def news_reply(prompt, **kw):
    if "where a picture explains better" in prompt:
        return {"figures": [{**FIGURE_REPLY[0], "section": "What an automated rule should check"}]}
    if "You are the editor" in prompt or "slides that stand above" in prompt:
        return model_reply(prompt)
    return reply(title="An exchange stopped withdrawals: what to check", body=NEWS_BODY)


class TestSlides:
    def test_text_and_slides_round_trip(self):
        assert blogslides.problems(SLIDES) == []
        assert blogslides.from_text(blogslides.to_text(SLIDES)) == SLIDES
        assert blogslides.from_text("") == []

    @pytest.mark.parametrize("change", [
        lambda s: s.pop(), lambda s: s.extend(copy.deepcopy(s) * 2),
        lambda s: s[0].update(title=s[1]["title"]), lambda s: s[0].pop("title"),
        lambda s: s[0].update(text="a <b>"), lambda s: s[0].update(value="x" * 25),
        lambda s: s[0].update(text=" padded"), lambda s: s[0].update(link="/x"),
        lambda s: s[1].update(items=["one"]), lambda s: s[2]["columns"].pop(),
        lambda s: s.__setitem__(0, {"title": "Only a title"}), lambda s: s.__setitem__(0, "text"),
    ])
    def test_what_is_refused(self, change):
        slides = copy.deepcopy(SLIDES)
        change(slides)
        assert blogslides.problems(slides)

    def test_the_words_on_a_slide_pass_the_same_gate(self):
        bad = [{"title": "This is guaranteed", "text": "x"}, *SLIDES[1:]]
        assert any("guaranteed" in p for p in blog.problems(article(slides=bad)))
        assert blog.problems(article(slides=SLIDES)) == []

    def test_slides_that_add_a_figure_are_not_used(self, monkeypatch):
        made = [{"slides": [{**SLIDES[0], "value": "37%"}, *SLIDES[1:]]}]
        monkeypatch.setattr(llm, "complete_json", lambda *a, **k: made[0])
        assert blogwriter.slides_for(article()) == []

    def test_they_reach_the_feed(self, owner, dest):  # noqa: F811
        item, target = file(owner, dest, slides=SLIDES)
        publishing.approve(item["id"], owner, mode="bulk")
        publishing.publish_target(target["id"])
        assert blog.feed()["articles"] == [article(slides=SLIDES)]


class TestWriting:
    def test_the_editors_changes_are_made_and_checked_again(self, on, owner, monkeypatch):  # noqa: F811
        prompts = []
        verdicts = [{"scores": dict.fromkeys(blogwriter._SCORES, 6),
                     "changes": [{"where": "the answer", "problem": "Too vague.", "fix": "Say why."}]},
                    APPROVING]

        def model(prompt, **kw):
            prompts.append(prompt)
            if "You are the editor" in prompt:
                return verdicts.pop(0)
            return model_reply(prompt)
        monkeypatch.setattr(llm, "complete_json", model)
        written = blogwriter.write("howto", "How to find look-ahead bias")
        assert any("Changes:" in p and "Too vague. Say why." in p for p in prompts)
        assert written["options"]["review"]["score"] == 9 and verdicts == []
        assert len(written["options"]["slides"]) == 3
        assert blog.problems(blog.article_of(written)) == []

    def test_a_worse_revision_is_not_kept(self, on, owner, monkeypatch):  # noqa: F811
        scores = [7, 5]
        titles = ["The first version of this article", "The second version of this article"]

        def model(prompt, **kw):
            if "You are the editor" in prompt:
                return {"scores": dict.fromkeys(blogwriter._SCORES, scores.pop(0)), "changes": []}
            if prompt.startswith("Write an article"):
                return reply(title=titles.pop(0))
            return model_reply(prompt)
        monkeypatch.setattr(llm, "complete_json", model)
        assert blogwriter.write("howto", "x")["title"].startswith("The first")

    def test_accuracy_caps_the_score(self, monkeypatch):
        scores = {**dict.fromkeys(blogwriter._SCORES, 10), "accuracy": 4}
        monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {"scores": scores})
        assert blogwriter.review(article(), "howto")["score"] == 4

    def test_an_edit_makes_the_review_stale(self, on):  # noqa: F811
        verdict = {**APPROVING, "score": 9, "notes": [], "of": blogwriter.fingerprint(article())}
        target = {"title": TITLE, "body": BODY, "options": {**OPTIONS, "review": verdict}}
        assert blogwriter.needs_person(target) == ""
        assert blogwriter.needs_person({**target, "body": BODY + "\n\nMore."})

    @pytest.mark.parametrize("text, words", [
        ("It is important to note that fees matter.", "Filler"),
        ("## Conclusion\n\nDone.", "heading"),
        ("word " * 120, "110 words"),
    ])
    def test_what_a_script_can_see(self, text, words):
        assert any(words in n for n in blogwriter.notes(article(body=f"{BODY}\n\n{text}")))


class TestNews:
    @pytest.fixture
    def model(self, monkeypatch):
        monkeypatch.setattr(llm, "complete_json", news_reply)

    def test_from_story_to_feed(self, owner, dest, model):  # noqa: F811
        story = make_story(1)
        client = client_for(owner)
        assert "Write this story" in client.get("/admin/pipeline/blog").text
        assert client.post(f"/admin/pipeline/blog/news/{story}").status_code == 303
        target_id = run_job()["target_id"]
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target_id,))
        assert target["options"]["category"] == blognews.CATEGORY
        assert target["options"]["review"]["notes"] == []
        assert "always approved by a person" in blogwriter.needs_person(target)
        page = client.get(f"/admin/pipeline/blog/{target_id}").text
        assert "https://www.coindesk.com/markets/exchange-pause" in page and "Approve and publish" in page
        client.post(f"/admin/pipeline/blog/{target_id}/approve")
        assert run_job("publish_target")["published"] == "blog"
        published = blog.feed()["articles"][0]
        assert [s["publisher"] for s in published["sources"]] == ["CoinDesk", "The Block"]
        assert "story_id" not in published and "review" not in published
        assert blognews.eligible(1) == []

    @pytest.mark.parametrize("change", [
        "verification_status = 'disputed'", "status = 'archived'",
        "latest_seen_at = now() - interval '4 days'"])
    def test_a_story_that_fell_apart_stops_the_article(self, owner, dest, model, change):  # noqa: F811
        story = make_story(1)
        blogwriter.request(1, owner["id"], "news", "A story", story_id=story)
        target_id = run_job()["target_id"]
        item = one("SELECT item_id FROM social_platform_targets WHERE id = %s", (target_id,))
        q(f"UPDATE crypto_news_stories SET {change} WHERE id = %s", (story,))
        assert publishing.approve(item["item_id"], owner, mode="bulk")["approved"] == []

    def test_one_publisher_is_not_enough(self, owner, dest, model):  # noqa: F811
        story = make_story(1)
        q("""UPDATE crypto_news_story_items SET publisher_relationship = 'syndicated'
              WHERE item_id = (SELECT max(item_id) FROM crypto_news_story_items)""")
        blogwriter.request(1, owner["id"], "news", "A story", story_id=story)
        assert "Only one independent publisher" in run_job()["failed"]

    def test_a_schedule_may_not_approve_news(self, owner, dest, model, monkeypatch):  # noqa: F811
        monkeypatch.setenv("AUTOPILOT_ENABLED", "true")
        make_story(1)
        client_for(owner).post("/admin/autopilot/create", data={
            "name": "News", "destination_ids": dest["id"], "auto_approve": "1", "use_crypto_news": "1"})
        plan = one("UPDATE autopilot_plans SET enabled = true, next_due_at = now() RETURNING *")
        assert autopilot.run_plan(plan["id"])["status"] == "drafted"
        assert one("SELECT options FROM social_platform_targets")["options"]["story_id"]

    def test_what_the_reports_do_not_support_is_named(self):
        reports = "CoinDesk: the exchange paused withdrawals for 6 hours after 1,200 users complained."
        assert blognews.notes("CoinDesk and The Block say 1200 users.", SOURCES, reports) == []
        found = " ".join(blognews.notes("Losses reached $45 million.", SOURCES, reports))
        assert "$45" in found and "names no publisher" in found
        copied = "CoinDesk, The Block: the exchange paused withdrawals for 6 hours after 1,200 users complained"
        assert any("Copied" in n for n in blognews.notes(copied, SOURCES, reports))

    @pytest.mark.parametrize("change", [
        lambda s: s.pop(), lambda s: s[1].update(url="https://coindesk.com/b"),
        lambda s: s[0].update(url="http://www.coindesk.com/a"),
        lambda s: s[0].update(url="https://user@www.coindesk.com/a"),
        lambda s: s[0].update(url="https://10.0.0.1/a"), lambda s: s[0].update(title="Hi"),
        lambda s: s[0].update(publishedAt="2026-13-01"), lambda s: s[0].pop("publisher"),
    ])
    def test_sources_that_are_refused(self, change):
        assert blognews.source_problems(SOURCES) == []
        sources = copy.deepcopy(SOURCES)
        change(sources)
        assert blognews.source_problems(sources)

    def test_a_guide_may_have_one_source(self):
        assert blog.problems(article(sources=SOURCES[:1])) == []
        assert any("address" in p for p in blog.problems(article(sources=[{**SOURCES[0], "url": "x"}])))


class TestPage:
    @pytest.fixture(autouse=True)
    def model(self, monkeypatch):
        monkeypatch.setattr(llm, "complete_json", model_reply)

    def test_it_is_in_the_pipeline(self, owner):  # noqa: F811
        assert any(e.href == "/admin/pipeline/blog" for e in nav.FIRST_PARTY)
        page = client_for(owner).get("/admin/pipeline/blog")
        assert page.status_code == 200 and "Before the first article" in page.text

    def test_write_edit_rewrite_approve(self, owner, dest):  # noqa: F811
        client = client_for(owner)
        client.post("/admin/pipeline/blog/write", data={
            "article_type": "howto", "topic": "How to find look-ahead bias", "slides": "1"})
        assert "Waiting to be written" in client.get("/admin/pipeline/blog").text
        target_id = run_job()["target_id"]
        here = f"/admin/pipeline/blog/{target_id}"
        form = {"title": TITLE, "body": BODY + "\n\nThis is guaranteed.", "tags": "backtesting",
                "blog_slug": OPTIONS["slug"], "blog_category": "backtesting",
                "blog_description": OPTIONS["description"], "blog_excerpt": OPTIONS["excerpt"],
                "blog_slides": blogslides.to_text(SLIDES)}
        client.post(f"{here}/edit", data=form)
        page = client.get(here).text
        assert "To fix before approval" in page and "Approve and publish" not in page
        client.post(f"{here}/approve")
        assert one("SELECT status FROM social_platform_targets")["status"] != "approved"

        client.post(f"{here}/rewrite", data={"instruction": "Shorter.", "slides": "1"})
        assert run_job() == {"target_id": target_id}
        target = one("SELECT * FROM social_platform_targets")
        assert target["options"]["slug"] == OPTIONS["slug"]
        assert "Approve and publish" in client.get(here).text
        client.post(f"{here}/approve")
        assert run_job("publish_target")["published"] == "blog"
        assert "Handed to the website" in client.get(here).text
        assert len(blog.feed()["articles"]) == 1

    def test_a_persons_edit_beats_a_running_rewrite(self, owner, dest, monkeypatch):  # noqa: F811
        _, target = file(owner, dest)
        blogwriter.request(1, owner["id"], "howto", TITLE, "Shorter.", target_id=target["id"])

        def model(prompt, **kw):
            q("UPDATE social_platform_targets SET title = 'Mine', updated_at = clock_timestamp()")
            return model_reply(prompt)
        monkeypatch.setattr(llm, "complete_json", model)
        assert "changed while" in run_job()["failed"]
        assert one("SELECT title FROM social_platform_targets")["title"] == "Mine"

    def test_a_failure_is_shown_and_can_be_tried_again(self, owner, on):  # noqa: F811
        blogwriter.request(1, owner["id"], "howto", "How to find look-ahead bias")
        assert "not connected" in run_job()["failed"]
        client = client_for(owner)
        assert "Not written" in client.get("/admin/pipeline/blog").text
        row = one("SELECT id FROM blog_requests")
        client.post(f"/admin/pipeline/blog/request/{row['id']}/retry")
        assert one("SELECT status FROM blog_requests")["status"] == "queued"

    def test_ideas_are_used_by_a_schedule_once(self, owner, dest, monkeypatch):  # noqa: F811
        ideas = {"ideas": [{"type": "risk", "topic": "How large should one position be?", "why": "w"},
                           {"type": "risk", "topic": TITLE, "why": "exists"},
                           {"type": "zzz", "topic": "Is there a guaranteed way to win?", "why": "bad"}]}
        file(owner, dest)
        monkeypatch.setattr(llm, "complete_json", lambda p, **k: ideas)
        client = client_for(owner)
        client.post("/admin/pipeline/blog/ideas")
        assert [r["topic"] for r in q("SELECT topic FROM blog_requests")] == \
            ["How large should one position be?"]
        plan = {"id": 0, "org_id": 1, "topics": []}
        subject = blogwriter.next_subject(plan)
        assert subject["type"] == "risk"
        blogwriter.settle(subject["request_id"], None)
        assert one("SELECT status FROM blog_requests")["status"] == "idea"

    def test_roles(self, owner, dest):  # noqa: F811
        _, target = file(owner, dest)
        viewer = client_for(user("blog-viewer@vyomquant.in", "viewer"))
        assert "Write the article" not in viewer.get("/admin/pipeline/blog").text
        here = f"/admin/pipeline/blog/{target['id']}"
        assert viewer.get(here).status_code == 200
        for path in ("/admin/pipeline/blog/write", "/admin/pipeline/blog/ideas",
                     "/admin/pipeline/blog/connect", f"{here}/edit", f"{here}/publish",
                     f"{here}/cancel"):
            assert viewer.post(path, data={}).status_code == 403, path
        viewer.post(f"{here}/approve")
        assert one("SELECT status FROM social_platform_targets")["status"] != "approved"

    def test_the_preview_never_runs_what_an_article_contains(self):
        from growth_api.app import blogui
        html = blogui.preview(article(body="<script>x</script> [a](javascript:x)", sources=[
            {"publisher": "P", "title": "T", "url": "javascript:x"}]))
        assert "<script" not in html and 'href="javascript' not in html
