"""The company workflows, end to end, with scripted models and stand-in services."""
from __future__ import annotations

from agentkit import (clean, drain, finish, mock, one, q, result, schema, state,  # noqa: F401
                      user)

from datetime import datetime, timedelta, timezone

import pytest

from growth_api.app.agents import (approvals, feed, orchestrator, policy_engine, worker, workflows)
from growth_api.app.agents.providers import ProviderError
from growth_api.app.agents.tools import http, razorpay, saas_client

SECTION = "## Acceptance criteria"


def actor(**by_title):
    """A model for a whole workflow: `by_title` maps part of a step's title to its flags, to extra
    tool calls made first, or to a callable."""
    def turn(req):
        if req.tools and req.tools[0]["name"] == "review__verdict":
            return "review__verdict", {"verdict": "pass", "problems": [], "note": ""}
        text = req.messages[0]["text"]
        title = text.split("\n")[0]
        plan = next((v for k, v in by_title.items() if k.replace("_", " ") in title), {})
        plan = plan if isinstance(plan, dict) else {"flags": plan}
        made = sum(m["role"] == "assistant" for m in req.messages)
        calls = [("knowledge__search", {"query": "product facts"}), *plan.get("calls", [])]
        if plan.get("error"):
            raise plan["error"]
        if made < len(calls):
            call = calls[made]
            return call(req) if callable(call) else call
        return finish({"flags": plan.get("flags")})(_restart(req))
    return turn


def _restart(req):
    from dataclasses import replace
    return replace(req, messages=[*req.messages, {"role": "user", "text": ""}])


def run(key, inputs=None, **by_title):
    mock.script(*[actor(**by_title)] * 90)
    row, started = workflows.start(1, key, inputs, user=user())
    assert started
    drain()
    return one("SELECT * FROM agent_workflow_runs WHERE id = %s", (row["id"],))


def steps(row) -> dict[str, str]:
    return {r["step_key"]: r["state"] for r in q(
        "SELECT step_key, state FROM agent_tasks WHERE workflow_run_id = %s", (row["id"],))}


@pytest.fixture
def saas(monkeypatch):
    """A stand-in SaaS. It answers with the contract's shape; it is not the SaaS."""
    monkeypatch.setenv("SAAS_API_BASE_URL", "https://saas.example.test")
    monkeypatch.setenv("SAAS_API_READ_SECRET", "r" * 32)
    replies: dict[str, dict] = {}

    def request(path, params=None, *, payload=None, timeout=15):
        return {"contract": "1", "data": replies.get(path, {}), "gaps": [],
                "as_of": "2027-01-02T00:00:00Z"}

    monkeypatch.setattr(saas_client, "request", request)
    return replies


def test_the_catalogue_is_sound():
    assert workflows.problems() == []
    assert len(workflows.WORKFLOWS) == 18


def test_each_step_has_its_own_instance_and_the_root_waits():
    row, _ = workflows.start(1, "customer_defect", {"report": "x"}, user=user())
    n = len(workflows.WORKFLOWS["customer_defect"].steps) + 1
    assert one("SELECT count(DISTINCT instance_key) AS n FROM agent_instances")["n"] == n
    assert steps(row)["root"] == "blocked"


@pytest.mark.parametrize("key,inputs", [("nope", {}), ("trading_incident", {}),
                                        ("seo_audit", {"extra": 1})])
def test_bad_starts_create_nothing(key, inputs):
    with pytest.raises(workflows.WorkflowError):
        workflows.start(1, key, inputs, user=user())
    assert one("SELECT count(*) AS n FROM agent_tasks")["n"] == 0


def test_the_same_trigger_starts_once():
    user()
    first = workflows.start(1, "seo_audit", trigger="schedule", dedupe_key="d1")
    again = workflows.start(1, "seo_audit", trigger="schedule", dedupe_key="d1")
    assert first[1] and not again[1] and first[0]["id"] == again[0]["id"]


# ---------------------------------------------------------------- 11.1 customer defect

def github(monkeypatch):
    monkeypatch.setenv("GITHUB_AGENT_TOKEN", "t" * 20)
    monkeypatch.setenv("GITHUB_AGENT_REPOSITORIES", "acme/app")
    writes = []

    def api(url, *, service, method="GET", payload=None, headers=None, **kw):
        path = url.split("api.github.com")[1]
        if method != "GET":
            writes.append((method, path))
        if path.endswith("/git/refs"):
            return {}
        if "/git/ref/heads/" in path:
            return {"object": {"sha": "abc"}}
        if path == "/repos/acme/app":
            return {"default_branch": "main"}
        raise AssertionError(path)

    monkeypatch.setattr(http, "call_json", api)
    return writes


def test_a_defect_goes_from_triage_to_a_drafted_reply_with_approved_writes(monkeypatch):
    writes = github(monkeypatch)
    branch = ("github__create_branch", {"repository": "acme/app", "branch": "agent/fix-login"})
    row = run("customer_defect", {"report": "Login fails"}, triage=["defect"],
              reproduce=["reproduced"], root_cause=["code_change"],
              fix={"calls": [branch]})
    assert steps(row)["fix"] == "awaiting_approval" and not writes and row["status"] == "running"
    approval = one("SELECT * FROM agent_approvals")
    approvals.decide(approval["id"], user(), "approved")
    drain()
    row = one("SELECT * FROM agent_workflow_runs")
    assert writes == [("POST", "/repos/acme/app/git/refs")]
    done = steps(row)
    assert done["billing"] == done["security"] == "cancelled"
    assert all(done[k] == "completed" for k in ("fix", "review", "regression", "release", "reply",
                                                "root")), done
    assert row["status"] == "completed"


def test_a_question_skips_engineering_and_still_drafts_a_reply():
    done = steps(run("customer_defect", {"report": "How do I?"}, triage=["how_to"]))
    assert done["reply"] == done["root"] == "completed"
    assert done["fix"] == done["reproduce"] == "cancelled"


def test_a_failed_step_makes_the_whole_workflow_partial():
    row = run("customer_defect", {"report": "Login fails"}, triage=["defect"],
              reproduce={"error": ProviderError("bad_request", "No.")})
    assert steps(row)["reproduce"] == "failed" and row["status"] == "partially_completed"


def test_a_missing_decision_flag_is_sent_back():
    row = run("customer_defect", {"report": "Login fails"})
    assert steps(row)["triage"] == "needs_human"


# ---------------------------------------------------------------- 11.2 crypto news

def test_news_reaches_the_review_queue_and_is_not_published():
    post = ("content__submit_for_publishing", {
        "title": "What the new rule means", "platforms": ["x"],
        "body": "A short, neutral note about the rule and what it changes for records."})
    row = run("crypto_news_campaign", {"topic": "rules"}, intelligence=["publishable"],
              compliance=["cleared"], submit_for_review={"calls": [post]})
    done = steps(row)
    assert done["queue"] == "completed" and done["decision"] == "cancelled", done
    targets = q("SELECT status, external_post_id FROM social_platform_targets")
    assert all(t["status"] != "published" and t["external_post_id"] is None for t in targets)


def test_sensitive_news_goes_to_a_decision_brief_and_writes_nothing():
    done = steps(run("crypto_news_campaign", {"topic": "collapse"}, intelligence=["sensitive"]))
    assert done["decision"] == "completed" and done["write"] == done["queue"] == "cancelled"


def test_content_that_fails_compliance_is_not_queued():
    done = steps(run("crypto_news_campaign", {"topic": "rules"}, intelligence=["publishable"],
                     compliance=["changes_needed"]))
    assert done["queue"] == "cancelled" and done["write"] == "completed"


# ---------------------------------------------------------------- 11.3 payments

def test_a_difference_is_explained_and_never_corrected(monkeypatch):
    monkeypatch.setenv("RAZORPAY_READ_KEY_ID", "id")
    monkeypatch.setenv("RAZORPAY_READ_KEY_SECRET", "s" * 12)
    monkeypatch.setattr(razorpay, "payments", lambda days: ([
        {"payment_id": "pay_1", "status": "captured", "amount_minor": 49900, "currency": "INR"}],
        True))
    row = run("payment_discrepancy", {"days": 7})
    compared = one("SELECT outcome, state FROM agent_tasks WHERE step_key = 'compare'")
    assert compared["outcome"]["flags"] == ["differences"]
    assert compared["outcome"]["data"]["gateway"]["missing_in_ledger"] == ["pay_1"]
    # The SaaS link is not configured here, so the comparison says that it is incomplete.
    assert compared["state"] == "partially_completed"
    assert steps(row)["proposal"] == "completed"
    assert one("SELECT count(*) AS n FROM payments")["n"] == 0


def test_without_sources_the_comparison_is_not_a_clean_result():
    row = run("payment_discrepancy")
    out = one("SELECT outcome FROM agent_tasks WHERE step_key = 'compare'")["outcome"]
    assert out["flags"] == ["not_compared"] and out["status"] == "partial"
    assert steps(row)["explain"] == "cancelled" and row["status"] == "partially_completed"


# ---------------------------------------------------------------- 11.4 onboarding

def test_onboarding_finds_the_stalled_step():
    for n in range(4):
        q("""INSERT INTO product_events (event, user_email) VALUES ('signed_up', %s)""",
          (f"p{n}@example.test",))
    done = steps(run("onboarding_review", {"days": 30}, diagnose=["content_gap"]))
    assert done["guide"] == "completed" and done["fault"] == "cancelled", done


# ---------------------------------------------------------------- 11.5 and 11.6 incidents

def test_a_trading_incident_alerts_people_and_changes_nothing(saas):
    user()
    row = run("trading_incident", {"what": "Orders are late"}, assessment=["customer_impact"])
    done = steps(row)
    assert done["alert"] == done["message"] == done["root"] == "completed", done
    assert one("SELECT count(*) AS n FROM notifications WHERE title LIKE '%%tell the owners%%'")["n"]
    assert one("SELECT count(*) AS n FROM agent_tool_calls WHERE mutates AND tool_key NOT LIKE "
               "'company.%%'")["n"] == 0


def test_a_trading_incident_without_the_saas_still_reaches_an_assessment():
    done = steps(run("trading_incident", {"what": "Orders are late"},
                     assessment=["undetermined"]))
    assert done["assess"] == "completed" and done["message"] == "cancelled"


def test_a_security_incident_with_exposed_data_drafts_a_notice_for_review():
    notice = ("company__save_document", {"kind": "legal_draft", "title": "Notice to customers",
                                         "body": "We are writing to tell you about an incident."})
    row = run("security_incident", {"report": "A bucket was public"}, assessment=["data_exposed"],
              notice_draft={"calls": [notice]})
    assert row["status"] == "completed", steps(row)
    draft = one("SELECT * FROM agent_artifacts WHERE kind = 'legal_draft'")
    assert draft["review"] == "needs_human_review" and "Not legal advice" in draft["body"]


def test_a_false_alarm_stops_early():
    done = steps(run("security_incident", {"report": "Odd login"}, assessment=["false_alarm"]))
    assert done["privacy"] == done["notice"] == done["fix"] == "cancelled"
    assert done["postmortem"] == "completed"


# ---------------------------------------------------------------- 11.7 partnerships

def contact() -> int:
    return one("""INSERT INTO contacts (kind, name, email, stage) VALUES
                  ('partner', 'Chart Club', 'hello@chart.example', 'researched') RETURNING id""")["id"]


BODY = ("Hello, we make tools for testing trading strategies on paper before using them. Would you "
        "like to see a short demo?")


def outreach(cid):
    draft = ("crm__draft_outreach", {"contact_id": cid, "subject": "A short demo", "body": BODY})

    def queue(req):
        row = one("SELECT * FROM drafts ORDER BY id DESC LIMIT 1")
        return "crm__queue_outreach", {"draft_id": row["id"], "subject": row["subject"],
                                       "body": row["body"]}
    return {"ask_to_send": {"calls": [queue]}, "partnership_outreach:_draft": {"calls": [draft]},
            "Partnership_outreach:_draft": {"calls": [draft]},
            "qualify": ["fit"], "compliance": ["cleared"]}


def test_outreach_waits_for_a_person_and_then_joins_the_existing_queue():
    cid = contact()
    row = run("partnership", {"prospect": "Chart Club", "contact_id": cid}, **outreach(cid))
    assert steps(row)["send"] == "awaiting_approval", steps(row)
    assert one("SELECT status FROM drafts")["status"] == "pending"
    approvals.decide(one("SELECT id FROM agent_approvals")["id"], user(), "approved")
    drain()
    draft = one("SELECT status, sent_at, decided_by FROM drafts")
    assert draft["status"] == "approved" and draft["sent_at"] is None and draft["decided_by"]


def test_an_opt_out_after_approval_still_stops_the_message():
    cid = contact()
    run("partnership", {"prospect": "Chart Club", "contact_id": cid}, **outreach(cid))
    approvals.decide(one("SELECT id FROM agent_approvals")["id"], user(), "approved")
    q("INSERT INTO suppression (email, reason) VALUES ('hello@chart.example', 'unsubscribed')")
    drain()
    assert one("SELECT status FROM drafts")["status"] == "pending"
    assert one("SELECT status FROM agent_approvals")["status"] == "invalidated"


def test_a_poor_fit_gets_no_message():
    done = steps(run("partnership", {"prospect": "Chart Club"}, qualify=["no_fit"]))
    assert done["draft"] == done["send"] == "cancelled"
    assert one("SELECT count(*) AS n FROM drafts")["n"] == 0


# ---------------------------------------------------------------- 11.8 briefings

def test_the_daily_briefing_reports_missing_figures_as_missing():
    row = run("daily_briefing")
    figures = one("SELECT outcome FROM agent_tasks WHERE step_key = 'figures'")["outcome"]
    missing = [x for x in figures["statements"] if x["kind"] == "not_available"]
    assert missing and all("not available" in x["text"] for x in missing)
    assert steps(row)["brief"] == "completed"
    platform = one("SELECT state, outcome FROM agent_tasks WHERE step_key = 'platform'")
    assert platform["state"] == "partially_completed"          # no SaaS connection here
    assert row["status"] == "partially_completed"
    sent = next(r for r in mock.requests if "briefing" in r.messages[0]["text"].split("\n")[0])
    assert "not available" in sent.messages[0]["text"]


def test_the_weekly_report_runs():
    assert steps(run("weekly_report"))["report"] == "completed"


# ---------------------------------------------------------------- 11.9 the rest

@pytest.mark.parametrize("key,inputs,flags", [
    ("feature_request", {"request": "Dark charts"}, {"requirements": ["worth_building"]}),
    ("bug_triage", {"repository": "acme/app"}, {}), ("seo_audit", {}, {}),
    ("partner_leads", {}, {}), ("weekly_finance", {}, {}),
    ("hiring", {"role": "Support lead"}, {}), ("docs_update", {"topic": "Backtests"}, {}),
    ("agent_quality", {}, {})])
def test_the_remaining_workflows_finish(key, inputs, flags):
    row = run(key, inputs, **flags)
    assert row["status"] in ("completed", "partially_completed"), steps(row)
    assert not {"needs_human", "failed", "blocked", "queued"} & set(steps(row).values()), steps(row)


def test_churn_review_stops_when_nobody_is_at_risk():
    assert steps(run("churn_review"))["explain"] == "cancelled"


# ---------------------------------------------------------------- schedules, events, switches

def test_schedules_fire_once_per_occurrence_and_only_when_enabled():
    user()
    monday = datetime(2027, 1, 4, 4, 30, tzinfo=timezone.utc)
    orchestrator.sweep()
    assert one("SELECT count(*) AS n FROM agent_workflow_runs")["n"] == 0
    workflows.start_due(monday)
    workflows.start_due(monday + timedelta(minutes=10))
    keys = sorted(r["workflow_key"] for r in q("SELECT workflow_key FROM agent_workflow_runs"))
    assert keys == ["daily_briefing", "weekly_report"]
    assert workflows.due(workflows.WORKFLOWS["daily_briefing"],
                         monday.replace(hour=12)) is None


def test_a_recorded_divergence_starts_one_review_a_day():
    user()
    q("""INSERT INTO reconciliation_divergences (measure, range_start, range_end, saas_value,
         growth_value) VALUES ('payments_count', '2027-01-01', '2027-01-02', '5', '4')""")
    now = datetime(2027, 1, 3, 15, tzinfo=timezone.utc)
    assert workflows.start_due(now) == 1 and workflows.start_due(now) == 0


def test_a_stopped_workflow_does_not_start_or_continue():
    owner = user()
    workflows.start(1, "seo_audit", user=owner)
    policy_engine.set_switch(1, "workflow", "seo_audit", True, user=owner, reason="pause")
    drain()
    assert not mock.requests
    with pytest.raises(workflows.WorkflowError, match="stopped"):
        workflows.start(1, "seo_audit", user=owner)


def event(n, kind="support_ticket.created", **data):
    return {"id": f"evt:{kind}:{n}", "version": 1, "type": kind, "occurred_at": "2027-01-02T08:00:00Z",
            "data": data or {"ticket_id": f"00000000-0000-4000-8000-{n:012d}"}}


def test_the_saas_feed_starts_work_once_per_event(saas, monkeypatch):
    user()
    monkeypatch.setenv("AGENT_SCHEDULES_ENABLED", "true")
    saas["/events"] = {"events": [event(1), event(2), {"bad": True}], "cursor": "c1", "more": False}
    assert feed.pull() == {"events": 2, "started": 2, "rejected": 1}
    assert feed.pull()["started"] == 0              # replayed page
    assert one("SELECT cursor FROM agent_feed_cursors WHERE name = 'saas-v1'")["cursor"] == "c1"
    saas["/events"] = {"events": [event(n, "deployment.failed", environment="live",
                                        exchange="binance") for n in range(5)],
                       "cursor": "c2", "more": False}
    assert feed.pull()["started"] == 1              # five failures, one incident


def test_a_broken_feed_keeps_its_place(monkeypatch, saas):
    from growth_api.app.agents.tool_registry import ToolFailure
    monkeypatch.setenv("AGENT_SCHEDULES_ENABLED", "true")
    monkeypatch.setattr(saas_client, "request", lambda *a, **k: (_ for _ in ()).throw(
        ToolFailure("unreachable", "Down.")))
    assert feed.pull()["error"] == "unreachable"
    assert one("SELECT cursor, last_error FROM agent_feed_cursors")["last_error"] == "unreachable"


def test_retention_removes_detail_and_keeps_the_record():
    run("seo_audit")
    q("UPDATE agent_tool_calls SET created_at = now() - interval '400 days'")
    q("UPDATE agent_run_steps SET created_at = now() - interval '400 days'")
    worker.purge()
    assert one("SELECT count(*) AS n FROM agent_tool_calls WHERE result IS NOT NULL")["n"] == 0
    assert one("SELECT count(*) AS n FROM agent_run_steps")["n"] == 0
    assert one("SELECT count(*) AS n FROM agent_tasks WHERE outcome IS NOT NULL")["n"] == 3
    assert worker.purge() == 0                      # at most once a day


