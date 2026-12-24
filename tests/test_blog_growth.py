"""Research, long articles, pictures, the search checklist, and what is learned after publishing."""
import base64
import copy
import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from growth_api.app import (blog, blogadvice, blogfigures, blogresearch, blogseo, blogui, blogwriter,
                            compliance, jobs, llm, publishing, searchconsole)
from growth_api.app.db import one, q
from tests.test_blog import (APPROVING, BODY, OPTIONS, TITLE, article, dest, file, model_reply,  # noqa: F401
                             on, owner)
from tests.test_blog_pipeline import client_for, run_job
from tests.test_social_meta import clean, migrated, user  # noqa: F401

FIGURES = [
    {"id": "costs", "kind": "bars", "title": "What costs take", "alt": "Bars for two fee tiers, 40 and 100.5 dollars",
     "caption": "More trades, more cost.", "unit": "$", "rows": [{"label": "Maker", "value": 40},
                                                                {"label": "Taker", "value": 100.5}]},
    {"id": "over-time", "kind": "line", "title": "Before and after costs", "alt": "Two lines that separate over time",
     "caption": "The gap widens.", "x": ["Jan", "Feb"], "rows": [{"label": "Before", "values": [0, 2]},
                                                                {"label": "After", "values": [0, -1.5]}]},
    {"id": "steps", "kind": "flow", "title": "Alert to order", "alt": "Three steps from an alert to an order",
     "caption": "In this order.", "rows": [{"label": "Alert"}, {"label": "Check", "text": "Limits"}, {"label": "Order"}]},
    {"id": "ready", "kind": "decision", "title": "Is it ready?", "alt": "Two questions with what to do after a no",
     "caption": "Stop at a no.", "end": "Run it on paper",
     "rows": [{"label": "Costs in?", "text": "Add them"}, {"label": "Is x = y?", "text": "Split it"}]},
]
MARKS = "\n\n".join(f"[[figure:{f['id']}]]" for f in FIGURES)
ILLUSTRATED = BODY.replace("\n\n## How to check it", f"\n\n{MARKS}\n\n## How to check it")


@pytest.fixture(autouse=True)
def tidy(migrated, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XAI_API_KEY", "test")
    for name in ("BLOG_WEB_RESEARCH", "GSC_SERVICE_ACCOUNT_JSON", "GSC_PROPERTY"):
        monkeypatch.delenv(name, raising=False)

    def empty():
        for table in ("blog_requests", "blog_rules", "blog_search_days", "blog_search_queries", "blog_search_state"):
            q(f"DELETE FROM {table}")
        q("DELETE FROM jobs WHERE starts_with(kind, 'blog')")
    empty()
    yield
    empty()


def go_live(owner, dest, days=90, **options):  # noqa: F811
    item, target = file(owner, dest, **options)
    assert publishing.approve(item["id"], owner, mode="bulk")["approved"] == ["blog"]
    assert publishing.publish_target(target["id"])["published"] == "blog"
    see(target["id"], days)
    return one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))


def see(target_id, days=0):
    live = datetime.now(timezone.utc) - timedelta(days=days, minutes=1)
    q("""UPDATE social_platform_post_data SET response_metadata = response_metadata || %s::jsonb
          WHERE target_id = %s""", (json.dumps({"live_at": live.isoformat()}), target_id))


class TestFigures:
    def test_text_and_figures_round_trip(self):
        assert blogfigures.from_text(blogfigures.to_text(FIGURES)) == FIGURES
        assert blog.problems(article(figures=FIGURES, body=ILLUSTRATED)) == []

    @pytest.mark.parametrize("change", [
        lambda f: f.clear(), lambda f: f.extend(copy.deepcopy(f)), lambda f: f[0].update(kind="photo"),
        lambda f: f[0].update(src="https://x.example/a.png"), lambda f: f[0].update(alt=""),
        lambda f: f[0].update(title="a <b> title"), lambda f: f[0].update(id="../x"),
        lambda f: f[1].update(id="costs"), lambda f: f[0]["rows"][0].update(value=-1),
        lambda f: f[0]["rows"][0].update(value="1"), lambda f: f[0]["rows"][0].update(value=True),
        lambda f: f[0]["rows"][0].update(value=float("nan")), lambda f: f[1]["rows"][0].update(values=[1]),
        lambda f: f[0].update(source="CoinDesk"), lambda f: f[2].update(unit="$"), lambda f: f[3].pop("end"),
        lambda f: f[0]["rows"].append(f[0]["rows"][0]), lambda f: f.__setitem__(0, "text"),
    ])
    def test_what_is_refused(self, change):
        figures = copy.deepcopy(FIGURES)
        change(figures)
        assert blogfigures.problems(figures, ILLUSTRATED)

    @pytest.mark.parametrize("body", [
        ILLUSTRATED.replace("[[figure:steps]]", ""), ILLUSTRATED + "\n\n[[figure:steps]]",
        ILLUSTRATED.replace("[[figure:steps]]", "See [[figure:steps]]."),
        ILLUSTRATED.replace("[[figure:steps]]", "    [[figure:steps]]"),
        ILLUSTRATED.replace("[[figure:steps]]", "```\n\n[[figure:steps]]\n\n```"), ILLUSTRATED + "\n\n[[figure:other]]"])
    def test_each_has_one_place(self, body):
        assert blogfigures.problems(FIGURES, body)

    def test_the_words_in_a_picture_pass_the_same_gate(self):
        bad = [{**FIGURES[2], "caption": "This is guaranteed."}]
        body = BODY.replace("\n\n## How", "\n\n[[figure:steps]]\n\n## How")
        assert any("guaranteed" in p.lower() for p in blog.problems(article(figures=bad, body=body)))

    def test_a_number_the_text_does_not_have_is_not_drawn(self, monkeypatch):
        chart = {**{k: v for k, v in FIGURES[0].items() if k != "id"}, "section": "What goes wrong"}
        prompts = []
        monkeypatch.setattr(llm, "complete_json", lambda p, **k: prompts.append(p) or {"figures": [chart]})
        assert blogfigures.make(TITLE, BODY, count="one")[0] == []
        assert "100.5" in prompts[1]
        figures, body = blogfigures.make(TITLE, BODY.replace("Start", "It costs $40 or $100.5. Start"), count="one")
        assert len(figures) == 1 and body.endswith(compliance.ASCI_FULL)
        assert body.index("[[figure:") < body.index("## How to check it")
        assert blog.problems(article(figures=figures, body=body)) == []

    def test_a_chart_with_a_source_uses_only_its_checked_facts(self):
        chart = {**FIGURES[0], "source": "CoinDesk"}
        facts = [{"publisher": "CoinDesk", "quote": "Fees are 40 or 100.5 dollars."}]
        assert blogfigures.unsupported(chart, "", facts) == []
        assert blogfigures.unsupported(chart, "40 100.5", [{**facts[0], "publisher": "Else"}])

    def test_the_preview_draws_them_and_escapes_their_words(self):
        figures = [{**FIGURES[2], "caption": "A & B in this order"}]
        html = blogui.preview(article(figures=figures, body=BODY + "\n\n[[figure:steps]]"))
        assert 'data-figure="steps"' in html and "A &amp; B" in html and "export function drawFigure" in html
        assert "[[figure:" not in html
        bad = blogui.preview(article(figures=[{**figures[0], "title": "</script><b>"}]))
        assert "</script><b>" not in bad


PAGE = b"""<html><head><title>Fees &amp; tiers</title><meta property="og:site_name" content="Example Exchange">
</head><body><script>ignored()</script><p>The taker fee is <b>0.05%</b> of the order\xe2\x80\x99s value for new accounts.</p>
</body></html>"""
QUOTE = "The taker fee is 0.05% of the order's value for new accounts."


class TestResearch:
    @pytest.fixture
    def pages(self, monkeypatch):
        opened = []

        def fetch(url, **kw):
            opened.append(url)
            if "missing" in url:
                raise OSError("404")
            return SimpleNamespace(body=PAGE)
        monkeypatch.setattr(blogresearch, "fetch_feed", fetch)
        return opened

    def fact(self, **changes):
        return {"claim": "New accounts pay 0.05% as takers.", "quote": QUOTE,
                "url": "https://docs.example.com/fees", **changes}

    def test_a_fact_is_kept_when_its_sentence_is_on_the_page(self, pages):
        facts, sources = blogresearch.checked_facts([self.fact(), self.fact(claim="Takers pay 0.05% there.")])
        assert len(facts) == 2 and len(pages) == 1
        assert sources == [{"publisher": "Example Exchange", "title": "Fees & tiers",
                            "url": "https://docs.example.com/fees"}]

    @pytest.mark.parametrize("changes", [
        {"quote": "The taker fee is 0.05% of the order's value for everybody."},
        {"claim": "New accounts pay 0.07% as takers."}, {"quote": "The taker fee"},
        {"url": "https://docs.example.com/missing"}, {"url": "http://docs.example.com/fees"},
        {"url": "https://www.reddit.com/r/x"}, {"url": "https://127.0.0.1/x"}, {"url": None}])
    def test_and_dropped_when_it_is_not(self, pages, changes):
        assert blogresearch.checked_facts([self.fact(**changes), "text", None]) == ([], [])

    def test_the_web_is_searched_only_when_switched_on(self, pages, monkeypatch):
        calls = []

        def model(prompt, **kw):
            calls.append(kw)
            return {"keyword": "Taker Fee", "questions": ["What is it?"], "facts": [self.fact()]}
        monkeypatch.setattr(llm, "complete_json", model)
        assert blogresearch.research("Fees")["facts"] == [] and "tools" not in calls[0]
        monkeypatch.setenv("BLOG_WEB_RESEARCH", "true")
        brief = blogresearch.research("Fees")
        assert calls[1]["tools"] == [{"type": "web_search"}]
        assert brief["keyword"] == "taker fee" and len(brief["facts"]) == 1
        assert blogresearch.sources_used(brief, "Example Exchange says so.") and \
            blogresearch.sources_used(brief, "Nobody is named.") == []

    def test_a_failed_search_falls_back(self, monkeypatch):
        monkeypatch.setenv("BLOG_WEB_RESEARCH", "true")

        def model(prompt, **kw):
            if kw.get("tools"):
                raise RuntimeError("no search")
            return {"keyword": "fees"}
        monkeypatch.setattr(llm, "complete_json", model)
        assert blogresearch.research("Fees")["keyword"] == "fees"

    def test_the_tool_reaches_the_model(self, monkeypatch):
        seen = {}

        def create(**kw):
            seen.update(kw)
            return SimpleNamespace(output_text='{"a": 1}', usage=None)
        monkeypatch.setattr(llm, "client", lambda: SimpleNamespace(responses=SimpleNamespace(create=create)))
        llm.complete_json("x", tools=[{"type": "web_search"}], json_object=False)
        assert seen["tools"] == [{"type": "web_search"}] and "text" not in seen
        assert seen["include"] == ["no_inline_citations"]


SENTENCE = "A rule that reads the closing price before the bar has closed knows something nobody knew at that time. "
HEADINGS = ["Where look-ahead bias comes from", "What it does to a result", "How to find it in code",
            "What to do about it", "When a check is not enough"]


def long_model(prompt, **kw):
    """The planner and the section writer, answered well; everything else as before."""
    if prompt.startswith("You plan articles"):
        return {"keyword": "look-ahead bias", "questions": ["What is look-ahead bias?"], "gaps": ["Costs"]}
    if prompt.startswith("Plan a long"):
        return {**{k: v for k, v in OPTIONS.items() if k != "slug"}, "title": "Look-ahead bias: find it in a backtest",
                "description": "What look-ahead bias is, how it gets into a backtest, and the four checks that find it "
                               "before you trust a result.",
                "sections": [{"heading": h, "points": ["x"]} for h in HEADINGS],
                "questions": ["Is it common?", "Does paper trading show it?", "Can a library cause it?"]}
    if "Write the opening" in prompt:
        return {"text": "Look-ahead bias is reading data too early. " + SENTENCE * 3}
    if "Write the section" in prompt:
        return {"text": "\n\n".join(f"### {x}\n\n{SENTENCE * 2}" for x in ("Is it common?", "On paper?", "A library?"))}
    if "Write section" in prompt:
        n = int(prompt.split("Write section ")[1].split(" ")[0])
        link = ["/features/backtesting", "/features/paper-trading", "/features/risk-management"][n % 3]
        return {"text": f"## {HEADINGS[n - 1]}\n\n" + "\n\n".join([f"Case {n}. " + SENTENCE * 3] * 5)
                        + f"\n\nRead about [this]({link})."}
    if "where a picture explains better" in prompt:
        reply = model_reply(prompt)
        return {"figures": [{**f, "section": h} for f, h in zip(reply["figures"], HEADINGS)]}
    return model_reply(prompt)


class TestLongArticles:
    def test_from_subject_to_a_complete_article(self, on, owner, monkeypatch):  # noqa: F811
        monkeypatch.setattr(llm, "complete_json", long_model)
        written = blogwriter.write("explainer", "What is look-ahead bias?")
        done = blog.article_of(written)
        assert blog.problems(done) == []
        assert blogseo.word_count(done["body"]) >= 1500 and done["body"].count("\n## ") == 6
        assert len(done["figures"]) == 2 and done["slides"]
        assert [c["fix"] for c in blogseo.check(done, written["options"]["brief"]) if not c["ok"]] == []
        assert blogwriter.needs_person(written) == ""

    def test_a_revision_that_lost_a_third_is_not_used(self, on, owner, monkeypatch):  # noqa: F811
        def model(prompt, **kw):
            if "You are the editor" in prompt:
                return {**APPROVING, "changes": [{"where": "x", "problem": "Vague.", "fix": "Say it."}]}
            return long_model(prompt, **kw)
        monkeypatch.setattr(llm, "complete_json", model)
        assert blogseo.word_count(blogwriter.write("explainer", "x")["body"]) >= 1500

    def test_reviewers_rules_reach_the_writer_and_the_editor(self, on, owner, monkeypatch):  # noqa: F811
        prompts = []
        monkeypatch.setattr(llm, "complete_json", lambda p, **k: prompts.append(p) or long_model(p, **k))
        assert blogwriter.add_rule(1, owner["id"], "Always show the fee in dollars.") == ""
        assert blogwriter.add_rule(1, owner["id"], "always show the fee in dollars.") == ""
        assert blogwriter.add_rule(1, owner["id"], "Short") and len(blogwriter.rules(1)) == 1
        blogwriter.write("explainer", "x")
        told = [p for p in prompts if "Always show the fee" in p]
        assert any("Write section" in p for p in told) and any("You are the editor" in p for p in told)

    def test_the_checklist_names_what_is_missing(self):
        missing = " ".join(blogseo.to_fix(article(), {"keyword": "slippage"}, {"/blog/x"}))
        for text in ("slippage", "words", "Common questions", "other articles"):
            assert text in missing


class TestVersions:
    def improve(self, client, target, action="improve"):
        client.post(f"/admin/pipeline/blog/{target['id']}/improve", data={"action": action})
        return one("SELECT * FROM social_platform_targets WHERE id = %s", (run_job()["target_id"],))

    def test_a_live_article_gets_a_newer_version(self, owner, dest, monkeypatch):  # noqa: F811
        monkeypatch.setattr(llm, "complete_json", model_reply)
        first = go_live(owner, dest)
        assert blog.feed()["articles"] == []
        client = client_for(owner)
        new = self.improve(client, first)
        assert new["id"] != first["id"] and new["status"] in publishing.REVIEWABLE
        assert (new["options"]["revises"], new["options"]["revision"]) == (first["id"], 2)
        client.post(f"/admin/pipeline/blog/{first['id']}/improve", data={"action": "improve"})
        assert one("SELECT count(*) AS n FROM blog_requests")["n"] == 1

        client.post(f"/admin/pipeline/blog/{new['id']}/approve")
        assert run_job("publish_target")["published"] == "blog"
        entry = blog.feed()["articles"][0]
        assert entry["revision"] == 2 and entry["slug"] == OPTIONS["slug"]
        seen = []
        monkeypatch.setattr(blog, "page_is_live", lambda *a: seen.append(a) or True)
        blog.live_check_job({"payload": {"target_id": new["id"]}})
        assert seen == [(OPTIONS["slug"], 2)]
        assert [t["id"] for t in blog.live_articles()] == [new["id"]]
        assert [t["id"] for t in blogui._articles(1)] == [new["id"]]
        third = self.improve(client, new)
        assert (third["options"]["revises"], third["options"]["revision"]) == (first["id"], 3)

    def test_a_version_that_lost_most_of_the_article_is_not_filed(self, owner, dest, monkeypatch):  # noqa: F811
        first = go_live(owner, dest, body=BODY.replace("## How", "Another word here. " * 900 + "\n\n## How"))
        monkeypatch.setattr(llm, "complete_json", model_reply)
        client_for(owner).post(f"/admin/pipeline/blog/{first['id']}/improve", data={"action": "improve"})
        assert "left out" in str(run_job())
        assert blogwriter.open_version(first["id"]) is None

    def test_only_the_title_and_description_change(self, owner, dest, monkeypatch):  # noqa: F811
        first = go_live(owner, dest)
        monkeypatch.setattr(llm, "complete_json", lambda p, **k: {
            "title": "Look-ahead bias and what it does to a backtest", "description": "d" * 120})
        new = self.improve(client_for(owner), first, "snippet")
        assert new["body"] == first["body"] and new["title"] != first["title"]
        assert new["options"]["excerpt"] == OPTIONS["excerpt"]

    def test_the_address_of_a_version_cannot_change(self, owner, dest, monkeypatch):  # noqa: F811
        monkeypatch.setattr(llm, "complete_json", model_reply)
        new = self.improve(client_for(owner), go_live(owner, dest))
        assert blog.target_problems(new) == []
        new["options"]["slug"] = "another-address"
        assert any("stays" in p for p in blog.target_problems(new))

    @pytest.mark.parametrize("shown, live", [('data-revision="2"', True), ('data-revision="1"', False), ("", False)])
    def test_the_old_page_does_not_count_as_the_new_version(self, monkeypatch, shown, live):
        page = f'<link rel="canonical" href="{blog.url_of("a-b")}"/><div {shown}></div>'
        monkeypatch.setattr(blog.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(page.encode()))
        assert blog.page_is_live("a-b", 2) is live

    def test_articles_may_link_to_live_articles_only(self, owner, dest):  # noqa: F811
        linked = article(slug="another", body=BODY + f"\n\nSee [it](/blog/{OPTIONS['slug']}).")
        assert any("not allowed" in p for p in blog.problems(linked))
        go_live(owner, dest)
        assert blog.problems(linked) == []

    def test_a_viewer_cannot_start_one(self, owner, dest):  # noqa: F811
        target = go_live(owner, dest)
        viewer = client_for(user("blog-viewer2@vyomquant.in", "viewer"))
        for path in (f"{target['id']}/improve", "rules", "rules/1/remove", "results/read"):
            assert viewer.post(f"/admin/pipeline/blog/{path}", data={"action": "improve"}).status_code == 403


class TestAdvice:
    @pytest.mark.parametrize("days, numbers, action, words", [
        (10, (0, 0, None, 0, 0), "", "Too early"),
        (40, (0, 0, None, 0, 0), "", "Not shown yet"),
        (90, (0, 0, None, 0, 0), "improve", "does not show"),
        (90, (10, 900, 6.0, 40, 900), "improve", "losing"),
        (90, (2, 900, 6.0, 0, 0), "snippet", "not opened"),
        (90, (4, 400, 14.0, 0, 0), "improve", "Close to"),
        (90, (60, 900, 4.0, 50, 800), "", "Doing its work"),
    ])
    def test_the_rules(self, days, numbers, action, words):
        target = {"live_at": datetime.now(timezone.utc) - timedelta(days=days, hours=1), "options": {}}
        seen = dict(zip(("clicks", "shown", "position", "clicks_before", "shown_before"), numbers))
        advice = blogadvice.advise(target, seen)
        assert advice["action"] == action and words in advice["title"]

    def test_searches_without_an_answer_are_named(self):
        target = {"id": 1, "title": TITLE, "body": BODY, "options": OPTIONS}
        found = blogadvice.unanswered(target, [{"query": "backtests reading prices"}, {"query": "funding rates"}])
        assert found == ["funding rates"]


def _key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    return private.public_key(), json.dumps({"type": "service_account", "private_key": pem,
                                             "client_email": "reader@example.iam.gserviceaccount.com",
                                             "token_uri": "https://evil.example/token"})


class TestSearchConsole:
    @pytest.fixture
    def google(self, monkeypatch):
        public, key = _key()
        monkeypatch.setenv("GSC_SERVICE_ACCOUNT_JSON", key)
        asked = []
        page = blog.url_of(OPTIONS["slug"])
        day = (datetime.now(timezone.utc).date() - timedelta(days=5)).isoformat()

        def answer(request):
            asked.append(request)
            if request.full_url == searchconsole.TOKEN_URL:
                return {"access_token": "t"}
            wanted = json.loads(request.data)["dimensions"]
            row = {"clicks": 2, "impressions": 300, "position": 6.0}
            return {"rows": {"date,page": [{"keys": [day, page], **row},
                                           {"keys": [day, page + "#part"], **row, "position": 12.0},
                                           {"keys": [day, blog.SITE + "/blog/category/backtesting"], **row}],
                             "page,query": [{"keys": [page, "funding rates"], **row}],
                             "query": [{"keys": ["backtest crypto bot"], **row}, {"keys": ["vyomquant"], **row}],
                             }[",".join(wanted)]}
        monkeypatch.setattr(searchconsole, "_open", answer)
        return SimpleNamespace(asked=asked, public=public)

    def test_it_reads_stores_and_advises(self, owner, dest, google):  # noqa: F811
        target = go_live(owner, dest)
        searchconsole.sweep()
        searchconsole.sweep()
        assert one("SELECT count(*) AS n FROM jobs WHERE kind = 'blog_search_sync'")["n"] == 1
        assert searchconsole.sync_job({}) == {"days": 1, "queries": 3}
        assert searchconsole.sync_job({}) == {"days": 1, "queries": 3}
        seen = blogadvice.numbers(OPTIONS["slug"])
        assert (seen["clicks"], seen["shown"], seen["position"]) == (4, 600, 9.0)
        assert searchconsole.site_queries() == ["backtest crypto bot"]
        assert searchconsole.site_queries("funding") == []
        assert one("SELECT count(*) AS n FROM notifications WHERE kind = 'blog_advice'")["n"] == 1
        client = client_for(owner)
        assert "Improve the title" in client.get("/admin/pipeline/blog").text
        page = client.get(f"/admin/pipeline/blog/{target['id']}").text
        assert "funding rates" in page and "not in the text" in page and "Seen, but not opened" in page

    def test_the_request_is_signed_and_goes_only_to_google(self, google):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        searchconsole.sync()
        assert {r.full_url.split("/")[2] for r in google.asked} == {"oauth2.googleapis.com", "www.googleapis.com"}
        import urllib.parse
        token = urllib.parse.parse_qs(google.asked[0].data.decode())["assertion"][0]
        unsigned, _, signature = token.rpartition(".")
        pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
        google.public.verify(pad(signature), unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
        assert json.loads(pad(unsigned.split(".")[1]))["scope"].endswith("webmasters.readonly")
        assert "sc-domain%3Avyomquant.in" in google.asked[1].full_url

    def test_a_refusal_says_what_to_do_and_never_shows_the_key(self, owner, dest, google, monkeypatch):  # noqa: F811
        def refuse(request):
            raise urllib.error.HTTPError(request.full_url, 403, "no", {}, None)
        monkeypatch.setattr(searchconsole, "_open", refuse)
        assert "Users and permissions" in searchconsole.sync_job({})["failed"]
        assert "Users and permissions" in client_for(owner).get("/admin/pipeline/blog").text
        monkeypatch.setenv("GSC_SERVICE_ACCOUNT_JSON", '{"private_key": "SECRET-TEXT"}')
        assert "SECRET" not in searchconsole.sync_job({})["failed"]

    def test_nothing_runs_without_a_key(self, owner, on):  # noqa: F811
        searchconsole.sweep()
        assert one("SELECT count(*) AS n FROM jobs WHERE kind = 'blog_search_sync'")["n"] == 0
        assert "Connect Google Search Console" in client_for(owner).get("/admin/pipeline/blog").text
        assert "blog_search_sync" in jobs.HANDLERS

    def test_an_address_belongs_to_an_article(self):
        assert searchconsole.slug_of(blog.SITE + "/blog/a-b?x=1") == "a-b"
        assert searchconsole.slug_of(blog.SITE + "/blog/category/x") == "" == searchconsole.slug_of(blog.SITE + "/blog")
