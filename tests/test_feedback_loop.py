"""The feedback loop: platform results -> per-platform scores -> playbooks -> the generators.

No live platform and no live model: Postiz and Grok are stubbed. The scoring, the learning,
the safety filter on guidelines and the injection into generation run for real.
"""
from __future__ import annotations

import json
import secrets

import pytest
from fastapi.testclient import TestClient

from tests.test_social_analytics import (CLEAN, account, clean, destination,  # noqa: F401
                                         manager, migrated, published_target)

from growth_api.app import (auth, content_orchestrator as orch, feedback, llm, main,  # noqa: E402
                            social)
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import postiz  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_feedback(clean):  # noqa: F811 - runs after the shared clean-up
    q("TRUNCATE content_performance, content_playbooks RESTART IDENTITY")
    feedback._LAST_SWEEP = 0.0
    yield


def _posts(manager, n=10, *, platform="x", question_wins=True):  # noqa: F811
    """`n` published posts, 30 h old, with real-looking figures. With `question_wins`, the
    posts that open with a question get the better engagement rate."""
    acct = account(platform)
    dest = destination(acct)
    targets = []
    for i in range(n):
        t = published_target(manager, dest, post_ids=(f"9{i:03d}",), age_hours=30)
        question = i % 2 == 0
        body = ("Why do backtests lie? " if question else "Backtests lie. ") + CLEAN
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s", (body, t["id"]))
        rate = (0.08 if question == question_wins else 0.02) + i * 0.001
        social.record_metrics(t, social.Metrics(True, "", {
            "impressions": 1000, "likes": int(1000 * rate), "comments": 2}))
        targets.append(one("SELECT * FROM social_platform_targets WHERE id = %s", (t["id"],)))
    return targets


class Reply:
    def __init__(self, body):
        self.body = body


class TestPostizAnalytics:
    def _target(self, manager):  # noqa: F811
        dest = destination(account("x"))
        t = published_target(manager, dest, post_ids=("1",))
        social.record_post(t, sequence=7, provider_post_id="",
                           provider_request_id="postiz:pz-42")
        return t

    def test_postiz_series_become_platform_metrics(self, manager, monkeypatch):  # noqa: F811
        t = self._target(manager)
        seen = {}
        monkeypatch.setattr(postiz, "enabled", lambda: True)
        monkeypatch.setattr(postiz, "_call", lambda path, **k: seen.update(path=path) or Reply([
            {"label": "Impressions", "data": [{"total": 120}, {"total": 480}]},
            {"label": "Likes", "data": [{"total": "7"}, {"total": 19}]},
            {"label": "Comments", "data": []}]))
        got = postiz.post_metrics(t)
        assert seen["path"] == "/public/v1/analytics/post/pz-42?date=30"
        assert got.available and got.values == {"impressions": 480, "likes": 19}

    def test_a_post_postiz_cannot_report_is_unavailable_not_zero(self, manager,  # noqa: F811
                                                                 monkeypatch):
        t = self._target(manager)
        monkeypatch.setattr(postiz, "enabled", lambda: True)
        monkeypatch.setattr(postiz, "_call", lambda path, **k: Reply({"missing": True}))
        got = postiz.post_metrics(t)
        assert not got.available and "no platform post id" in got.reason

    def test_postiz_only_platforms_now_collect(self):
        assert all(p.metrics is postiz.post_metrics for p in postiz.postiz_only_providers())


class TestScoring:
    def test_posts_are_ranked_within_their_platform(self, manager):  # noqa: F811
        _posts(manager, 10)
        assert feedback.score_all(1) == 10
        rows = q("SELECT * FROM content_performance ORDER BY percentile")
        assert rows[0]["basis"] == "engagement per impression"
        assert 0 < float(rows[0]["percentile"]) < float(rows[-1]["percentile"]) < 100
        # The winners are the question-opening posts, as the figures say.
        assert rows[-1]["features"]["opens_with_question"] is True
        assert rows[0]["features"]["opens_with_question"] is False

    def test_a_post_without_figures_is_not_scored_as_zero(self, manager):  # noqa: F811
        dest = destination(account("x"))
        t = published_target(manager, dest, age_hours=30)
        social.record_metrics(t, social.Metrics(False, "X tier does not expose this"))
        assert feedback.score_all(1) == 0
        assert one("SELECT count(*) AS n FROM content_performance")["n"] == 0

    def test_reach_and_engagement_read_each_platforms_vocabulary(self):
        reach, eng = feedback.reach_and_engagement(
            {"impression_count": 500, "like_count": 10, "retweet_count": 2, "reply_count": 1})
        assert reach == 500 and eng == 10 + 2 * 3 + 1 * 2
        assert feedback.reach_and_engagement({}) == (None, None)


class TestLearning:
    def test_too_few_posts_write_no_playbook(self, manager):  # noqa: F811
        _posts(manager, feedback.MIN_POSTS - 2)
        feedback.score_all(1)
        assert feedback.learn(1, "x") is None

    def test_the_model_phrases_guidelines_and_unsafe_ones_are_dropped(self, manager,  # noqa: F811
                                                                      monkeypatch):
        _posts(manager, 10)
        feedback.score_all(1)
        prompts = []

        def fake(prompt, **kw):
            prompts.append(prompt)
            return {"guidelines": [
                {"guideline": "Open with the question the post answers.",
                 "evidence": "question openers averaged the 75th percentile vs 25th"},
                {"guideline": "Promise guaranteed returns to lift clicks.",
                 "evidence": "made up"},
                {"guideline": "", "evidence": "empty"}]}

        monkeypatch.setattr(llm, "complete_json", fake)
        book = feedback.learn(1, "x")
        assert book["version"] == 1 and book["written_by"] == "grok"
        assert [g["guideline"] for g in book["guidelines"]] == [
            "Open with the question the post answers."]
        assert "TOP POSTS" in prompts[0] and "Why do backtests lie?" in prompts[0]
        again = feedback.learn(1, "x")
        assert again["version"] == 2
        assert one("SELECT count(*) AS n FROM content_playbooks WHERE active")["n"] == 1

    def test_without_the_model_the_statistics_still_teach(self, manager, monkeypatch):  # noqa: F811
        _posts(manager, 10)
        feedback.score_all(1)

        def broken(*a, **k):
            raise RuntimeError("no model")

        monkeypatch.setattr(llm, "complete_json", broken)
        book = feedback.learn(1, "x")
        assert book["written_by"] == "statistics"
        text = json.dumps(book["guidelines"])
        assert "opening with a question" in text.lower() and "percentile" in text

    def test_the_sweep_scores_and_writes_once_there_is_enough(self, manager,  # noqa: F811
                                                              monkeypatch):
        monkeypatch.setattr(llm, "complete_json", lambda *a, **k: {"guidelines": [
            {"guideline": "Open with a question.", "evidence": "75th vs 25th percentile"}]})
        _posts(manager, 10)
        assert feedback.sweep() == 1
        assert feedback.sweep() == 0                      # throttled within the hour


class TestUsingWhatWasLearned:
    def _book(self, paused=False):
        q("""INSERT INTO content_playbooks (org_id, platform, version, guidelines, stats,
                                            sample_size, written_by, active, paused)
             VALUES (1,'x',3,%s::jsonb,'{}'::jsonb,12,'grok',true,%s)""",
          (json.dumps([{"guideline": "Open with a question.",
                        "evidence": "75th vs 25th percentile"}]), paused))

    def test_guidance_names_the_playbook_and_keeps_the_rules_on_top(self):
        self._book()
        text, used = feedback.guidance(1, ["x", "linkedin"])
        assert used == {"x": 3}
        assert "Open with a question." in text and "never override compliance" in text
        assert "one in five" in text

    def test_a_paused_playbook_is_not_used(self):
        self._book(paused=True)
        assert feedback.guidance(1, "x") == ("", {})

    def test_generated_drafts_carry_the_playbook_and_record_its_version(self, monkeypatch):
        self._book()
        admin = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                       VALUES ('a@x.test','a','admin',1,'x')
                       RETURNING id, email, name, role, org_id""")
        seen = []
        monkeypatch.setattr(llm, "draft_content",
                            lambda prompt, channel, angle=None, instruction=None:
                            seen.append(prompt) or {"title": "t", "body": CLEAN})
        detail = orch.create_content_run(org_id=1, user=admin, topic="Fees matter",
                                         formats=["text"], channels=["x"])
        assert detail["run"]["editorial_brief"]["playbooks"] == {"x": 3}
        orch.content_output_generate_job({"payload": {"output_id": detail["outputs"][0]["id"]}})
        assert "Open with a question." in seen[0]


class TestLearningPage:
    def _client(self):
        u = one("""INSERT INTO users (email, name, role, active, org_id)
                   VALUES ('o@x.test','o','admin',true,1) RETURNING id""")
        token = secrets.token_urlsafe(32)
        q("INSERT INTO sessions (token_hash, user_id, expires_at) "
          "VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), u["id"]))
        c = TestClient(main.app)
        c.cookies.set(auth.SESSION_COOKIE, token)
        return c

    def test_the_page_shows_progress_and_the_reason_figures_are_missing(self, manager):  # noqa: F811
        dest = destination(account("x"))
        t = published_target(manager, dest, age_hours=30)
        social.record_metrics(t, social.Metrics(False, "Postiz is not configured"))
        page = self._client().get("/admin/pipeline/results/learning").text
        assert "What the AI learned" in page and "Postiz is not configured" in page
        assert f"0 of {feedback.MIN_POSTS} scored posts needed" in page

    def test_hand_posted_results_can_be_entered(self, manager):  # noqa: F811
        acct = account("instagram")
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="instagram",
                                         external_destination_id="ig", destination_name="IG",
                                         connection_mode="manual")
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
        t = published_target(manager, social.destination(dest["id"], 1), age_hours=30)
        c = self._client()
        assert f"/admin/pipeline/results/learning/manual/{t['id']}" in c.get(
            "/admin/pipeline/results/learning").text
        r = c.post(f"/admin/pipeline/results/learning/manual/{t['id']}",
                   data={"impressions": "900", "likes": "45", "comments": ""},
                   follow_redirects=False)
        assert r.status_code == 303 and "saved" in r.headers["location"].lower()
        m = social.latest_metrics(t["id"])
        assert m["available"] and m["metrics"] == {"impressions": 900, "likes": 45}
