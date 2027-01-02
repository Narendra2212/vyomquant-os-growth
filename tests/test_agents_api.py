"""The AI Company's JSON API and pages, through signed-in sessions of each role."""
from __future__ import annotations

from agentkit import (clean, drain, finish, mock, one, q, result, schema, state,  # noqa: F401
                      submit, user)

import hashlib
import re
import secrets
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from growth_api.app import auth, main
from growth_api.app.agents import approvals, config, memory, policy_engine, registry, service
from growth_api.app.agents.api import widgets
from test_agents_safety import tools  # noqa: F401

ROOT = "/admin/company"
PAGES = [href for _, href, _ in widgets.TABS]
OBJECTIVE = {"objective": "Write a short note about exchange setup.", "agent_key": "chief_of_staff"}


def at(role: str, org: int = 1, name: str | None = None) -> TestClient:
    who = user(role, name or f"{role.capitalize()} {org}", org)
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + interval '1 hour')""",
      (hashlib.sha256(token.encode()).hexdigest(), who["id"]))
    # No `with`: the app's start-up is not needed and would seed accounts.
    client = TestClient(main.app, follow_redirects=False)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


@pytest.fixture
def waiting(tools):  # noqa: F811
    """A task stopped at an approval request."""
    user()
    mock.script(("fake__post", {"what": "<b>Launch note</b>"}), finish(None), finish(None))
    task = submit()
    drain()
    return task, one("SELECT * FROM agent_approvals ORDER BY id DESC LIMIT 1")


@pytest.fixture
def other_org():
    row = one("SELECT id FROM organisations WHERE id <> 1 LIMIT 1") or one(
        "INSERT INTO organisations (slug, name) VALUES ('other-co', 'Other Co') RETURNING id")
    registry.seed(row["id"])
    return row["id"]


# ---------------------------------------------------------------- pages

class Audit(HTMLParser):
    """The accessibility basics a server-rendered page can get wrong."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.labels, self.fields, self.ids, self.h1, self.current = set(), [], [], 0, 0
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.append(a["id"])
        if tag == "label" and a.get("for"):
            self.labels.add(a["for"])
        if tag in ("input", "select", "textarea") and a.get("type") not in ("hidden", "checkbox",
                                                                           "submit"):
            self.fields.append((a.get("id"), a.get("aria-label")))
        self.h1 += tag == "h1"
        self.current += a.get("aria-current") == "page"


@pytest.mark.parametrize("role", ["viewer", "manager", "owner"])
def test_all_fifteen_pages_open_empty_and_filled(role, waiting):
    assert len(PAGES) == 15
    client = at(role)
    for filled in (True, False):
        if not filled:
            q("TRUNCATE agent_tasks, agent_workflow_runs, agent_memory_items CASCADE")
        for path in PAGES:
            got = client.get(path)
            assert got.status_code == 200, (path, got.status_code)
            page = Audit(got.text)
            main_ids = [i for i in page.ids if i]
            assert page.h1 == 1 and page.current >= 1, path
            assert len(main_ids) == len(set(main_ids)), (path, "two elements share an id")
            assert all(i in page.labels or aria for i, aria in page.fields), (path, page.fields)


def test_signed_out_people_see_nothing():
    client = TestClient(main.app, follow_redirects=False)
    assert all(client.get(p).status_code == 303 for p in PAGES)
    assert client.post("/api/agent-tasks", json=OBJECTIVE).status_code == 401


def test_a_definition_is_shown_apart_from_its_instances():
    client = at("owner")
    first, second = submit(), submit("Write the other weekly note for the team.")
    keys = [str(r["instance_key"]) for r in q("SELECT instance_key FROM agent_instances ORDER BY id")]
    page = client.get(f"{ROOT}/agents/chief_of_staff").text
    assert len(set(keys)) == 2 and all(k[:8] in page for k in keys)
    for task, key, not_key in ((first, *keys), (second, *reversed(keys))):
        text = client.get(f"{ROOT}/activity/{task['task_id']}").text
        assert key in text and not_key not in text and "Why this agent" in text


def test_the_agent_list_filters():
    client = at("viewer")
    everyone = client.get("/api/agents").json()
    assert everyone["total"] == 52
    legal = client.get("/api/agents?department=legal").json()["items"]
    assert legal and all(a["department"] == "legal" for a in legal)
    assert client.get("/api/agents?search=zzzz").json()["total"] == 0
    assert "No agents match" in client.get(f"{ROOT}/agents?search=zzzz").text
    assert "system_prompt" not in client.get("/api/agents").text
    assert client.get("/api/agents/nobody").status_code == 404


def test_a_finished_task_shows_evidence_and_keeps_suggestions_apart():
    user()
    mock.script(finish({"statements": [{"text": "The guide covers three exchanges.", "kind": "fact",
                                        "source": "knowledge.search"},
                                       {"text": "Traffic may rise.", "kind": "speculation", "source": ""}],
                        "recommendations": ["Add a fourth exchange <script>alert(1)</script>"]}),
                finish(None))
    task = submit()
    drain()
    # The second scripted turn is the answer; both carry the same shape.
    text = at("manager").get(f"{ROOT}/activity/{task['task_id']}").text
    assert state(task["task_id"]) == "completed"
    for part in ("Verification", "Timeline", "Tools used", "knowledge.search", "Verdict"):
        assert part in text
    assert "<script>alert(1)" not in text


def test_lists_page_and_search():
    client = at("viewer")
    for n in range(30):
        submit(f"Write note number {n} for the archive.", title=f"Archive note {n}")
    first = client.get("/api/agent-tasks?page_size=20").json()
    second = client.get("/api/agent-tasks?page_size=20&page=2").json()
    ids = [t["task_id"] for t in first["items"] + second["items"]]
    assert first["total"] == 30 and len(set(ids)) == 30
    assert "Page 2 of 2" in client.get(f"{ROOT}/activity?page=2").text
    assert client.get("/api/agent-tasks?search=Archive note 17").json()["total"] == 1
    assert client.get("/api/agent-tasks?search=100%").json()["total"] == 0
    assert client.get("/api/agent-tasks?page=0").status_code == 422
    assert client.get("/api/agent-tasks?page_size=5000").status_code == 422


def test_private_work_hides_its_content_from_viewers():
    user()
    task = submit("Look at the account history for this customer.", data_class="customer_sensitive",
                  inputs={"detail": "PRIVATE-DETAIL"})
    q("UPDATE agent_tasks SET outcome = %s WHERE task_id = %s",
      ('{"summary": "PRIVATE-OUTCOME"}', task["task_id"]))
    url = f"{ROOT}/activity/{task['task_id']}"
    seen = at("viewer").get(url).text
    assert "PRIVATE-DETAIL" not in seen and "PRIVATE-OUTCOME" not in seen
    assert "PRIVATE-OUTCOME" in at("manager").get(url).text


# ---------------------------------------------------------------- roles, organisations, forgery

#: (method, path, body, lowest role that may)
ACTIONS = [
    ("post", "/api/agent-tasks", OBJECTIVE, "editor"),
    ("post", "/api/company/command", {"text": "Write a note about fees.", "preview": True}, "editor"),
    ("post", "/api/company/workflows/daily_briefing", {}, "editor"),
    ("post", "/api/agent-tasks/1/cancel", {"reason": "Not needed"}, "manager"),
    ("post", "/api/agent-tasks/1/retry", {}, "manager"),
    ("post", "/api/agent-tasks/1/reassign", {"agent_key": "qa_lead", "reason": "Fits"}, "manager"),
    ("get", "/api/approvals", None, "manager"), ("get", "/api/agent-usage", None, "manager"),
    ("post", "/api/approvals/1/decision", {"decision": "approved", "payload_hash": "0" * 64}, "manager"),
    ("post", "/api/company/switches", {"scope": "all", "active": True, "reason": "Testing"}, "admin"),
    ("patch", "/api/agents/chief_of_staff", {"expected_version": 1, "changes": {"autonomy": 0}}, "owner"),
]
ORDER = ["viewer", "editor", "manager", "admin", "owner"]


@pytest.mark.parametrize("method,path,body,lowest", ACTIONS)
def test_each_action_needs_its_role(method, path, body, lowest):
    below = ORDER[ORDER.index(lowest) - 1]
    kw = {"json": body} if body is not None else {}
    assert getattr(at(below), method)(path, **kw).status_code == 403
    assert getattr(at(lowest), method)(path, **kw).status_code != 403


def test_another_organisation_finds_nothing(other_org, waiting):
    task, approval = waiting
    stranger = at("owner", other_org)
    tid = task["task_id"]
    assert stranger.get("/api/agent-tasks").json()["total"] == 0
    for path in (f"{ROOT}/activity/{tid}", f"{ROOT}/approvals/{approval['id']}", "/api/agent-runs/1"):
        assert stranger.get(path).status_code == 404, path
    body = {"decision": "approved", "payload_hash": approval["payload_hash"]}
    assert stranger.post(f"/api/approvals/{approval['id']}/decision", json=body).status_code == 404
    assert stranger.post(f"/api/agent-tasks/{tid}/cancel", json={"reason": "Mine now"}).status_code == 404
    assert stranger.post(f"{ROOT}/activity/{tid}/cancel", data={"reason": "Mine"}).status_code == 404
    assert approvals.current(approval["id"])["status"] == "pending"


def test_a_form_on_another_site_changes_nothing(waiting):
    task, approval = waiting
    client, away = at("owner"), {"Origin": "https://evil.example"}
    for path, data in ((f"{ROOT}/approvals/{approval['id']}", {"decision": "approved"}),
                       (f"{ROOT}/activity/{task['task_id']}/cancel", {"reason": "x"}),
                       (f"{ROOT}/switches", {"what": "all:*", "active": "yes", "reason": "no"}),
                       (f"{ROOT}/console/start", {"text": "Write a note"})):
        assert client.post(path, data=data, headers=away).status_code == 403, path
    assert approvals.current(approval["id"])["status"] == "pending"


@pytest.mark.parametrize("extra", [{"state": "completed"}, {"org_id": 2}, {"autonomy": 3}, {"budget": 99},
                                   {"objective": "x"}, {"objective": "y" * 7000}, {"risk": "none"}])
def test_requests_with_unknown_or_bad_fields_are_refused(extra):
    assert at("editor").post("/api/agent-tasks", json={**OBJECTIVE, **extra}).status_code == 422


# ---------------------------------------------------------------- tasks

def test_creating_twice_with_one_key_makes_one_task():
    client = at("editor")
    body = {**OBJECTIVE, "idempotency_key": "note-2027-01"}
    first, second = (client.post("/api/agent-tasks", json=body).json() for _ in range(2))
    assert first["created"] and not second["created"] and first["task_id"] == second["task_id"]
    assert client.get(first["link"]).status_code == 200


def test_bad_requests_say_why(monkeypatch):
    client = at("manager")
    assert client.post("/api/agent-tasks", json={**OBJECTIVE, "agent_key": "nobody"}).status_code == 400
    assert client.post("/api/agent-tasks/999/cancel", json={"reason": "Gone"}).status_code == 404
    assert client.post("/api/company/workflows/customer_defect", json={}).status_code == 400
    monkeypatch.setattr(service, "SUBMITS_PER_HOUR", 0)
    assert client.post("/api/agent-tasks", json=OBJECTIVE).status_code == 429
    monkeypatch.setenv("AGENT_RUNTIME_ENABLED", "false")
    monkeypatch.setattr(service, "SUBMITS_PER_HOUR", 5)
    assert client.post("/api/agent-tasks", json=OBJECTIVE).status_code == 503
    assert "switched off" in client.get(ROOT).text


def test_a_person_steers_a_task_from_its_page():
    client = at("manager")
    mock.script(("company__request_human", {"question": "Which week?", "why": "It is not stated."}))
    task = submit(by=user())
    drain()
    url = f"{ROOT}/activity/{task['task_id']}"
    assert "Record your own result" in client.get(url).text
    done = client.post(f"{url}/retry", data={"note": "The week of 4 January."})
    assert done.headers["location"].endswith("msg=retried") and state(task["task_id"]) == "queued"
    moved = client.post(f"{url}/reassign", data={"agent_key": "qa_test_strategy", "reason": "A guide"})
    assert moved.headers["location"].endswith("msg=reassigned")
    assert client.post(f"{url}/cancel", data={"reason": "No longer needed"}).status_code == 303
    assert state(task["task_id"]) == "cancelled"
    again = client.post(f"{url}/cancel", data={"reason": "Twice"})
    assert again.status_code == 303 and "Steer this task" not in client.get(url).text
    assert "Steer" not in at("viewer").get(url).text


# ---------------------------------------------------------------- approvals

def test_approving_on_the_page_runs_the_action_once(waiting, tools):  # noqa: F811
    task, approval = waiting
    client, url = at("owner"), f"{ROOT}/approvals/{approval['id']}"
    page = client.get(url).text
    assert "&lt;b&gt;Launch note" in page and "<b>Launch note" not in page
    hashed = re.search(r"name=payload_hash value=\"(\w{64})\"", page).group(1)
    wrong = client.post(url, data={"decision": "approved", "payload_hash": "0" * 64})
    assert "error=" in wrong.headers["location"] and not tools
    assert client.post(url, data={"decision": "approved"}).status_code == 422
    client.post(url, data={"decision": "approved", "payload_hash": hashed})
    drain()
    assert tools == [{"what": "<b>Launch note</b>"}]
    repeat = client.post(url, data={"decision": "approved", "payload_hash": hashed})
    assert "error=" in repeat.headers["location"] and len(tools) == 1
    who = one("SELECT decided_by FROM agent_approvals")["decided_by"]
    assert who == user("owner", "Owner 1")["id"]


def test_rejected_and_expired_requests_are_shown_and_do_nothing(waiting, tools):  # noqa: F811
    _, approval = waiting
    client, url = at("owner"), f"{ROOT}/approvals/{approval['id']}"
    data = {"decision": "rejected", "payload_hash": approval["payload_hash"]}
    assert "error=" in client.post(url, data=data).headers["location"]          # a reason is needed
    q("UPDATE agent_approvals SET expires_at = now() - interval '1 minute'")
    late = client.post(url, data={**data, "decision": "approved"})
    assert "expired" in late.headers["location"]
    assert "Approve this exact action" not in client.get(url).text
    assert f"approvals/{approval['id']}" in client.get(f"{ROOT}/approvals?status=expired").text
    drain()
    assert not tools


# ---------------------------------------------------------------- the console

@pytest.mark.parametrize("text,kind,what", [
    ("What needs my approval?", "question", "approvals"), ("How much have we spent?", "question", "spend"),
    ("What is running?", "question", "running"), ("Anything stuck?", "question", "stuck"),
    ("Give me the daily briefing", "workflow", "daily_briefing"),
    ("Reconcile last week's payments", "workflow", "payment_discrepancy"),
    ("Review our privacy policy for gaps", "task", ""), ("Write a guide for connecting an exchange", "task", "")])
def test_commands_are_read_by_rules(text, kind, what):
    plan = service.interpret(1, text)
    assert plan["kind"] == kind and what in (plan.get("question") or plan.get("workflow") or "")


@pytest.mark.parametrize("text", ["Refund the customer 200 rupees", "Deploy the new build to production",
                                  "Close all positions for this account", "Suspend that account now"])
def test_commands_beyond_every_agent_say_so(text):
    client = at("editor")
    plan = client.post("/api/company/command", json={"text": text, "preview": True}).json()
    assert plan["kind"] == "task" and "No agent can do this" in plan["note"]
    assert one("SELECT count(*) AS n FROM agent_tasks")["n"] == 0


def test_the_console_previews_then_starts():
    client = at("editor")
    shown = client.get(f"{ROOT}/console", params={"q": "Write a guide for connecting an exchange"}).text
    assert "This is what will happen" in shown and "Create task" in shown
    assert one("SELECT count(*) AS n FROM agent_tasks")["n"] == 0
    went = client.post(f"{ROOT}/console/start", data={"text": "Write a guide for connecting an exchange"})
    assert went.status_code == 303 and "/activity/" in went.headers["location"]
    assert "can start work" in at("viewer").get(f"{ROOT}/console?q=Write a guide for fees").text
    got = client.post("/api/company/command", json={"text": "How much have we spent?"}).json()
    assert "$0.00" in got["answer"] and not mock.requests


def test_company_figures_are_for_managers():
    text = "Show me the signup figures"
    assert "managers" in at("editor").post("/api/company/command", json={"text": text}).json()["answer"]
    assert at("manager").post("/api/company/command", json={"text": text}).json()["items"]
    assert at("viewer").get("/api/company/overview").json()["metrics"] is None
    figures = at("manager").get("/api/company/overview").json()["metrics"]
    assert all(m["source"] and m["window"] and (m["value"] is not None or m["gap"]) for m in figures)


# ---------------------------------------------------------------- owner controls

def test_an_owner_changes_an_agent_and_a_stale_form_is_refused():
    client = at("owner")
    row = registry.get(1, "chief_of_staff")
    form = {"expected_version": "1", "status": "active", "autonomy": "1", "tier": "fast",
            "tools": row["config"]["tools"], "note": "Cheaper for now",
            "system_prompt": registry.prompt_for(row["id"], 1),
            **{f"limit_{k}": str(v) for k, v in row["config"]["limits"].items()}}
    url = f"{ROOT}/agents/chief_of_staff"
    assert client.post(url, data=form).headers["location"].endswith("msg=saved")
    now = registry.get(1, "chief_of_staff")
    assert now["version"] == 2 and now["config"]["model_policy"]["tier"] == "fast"
    assert registry.prompt_for(row["id"], 2) == registry.prompt_for(row["id"], 1)
    assert "error=" in client.post(url, data={**form, "autonomy": "2"}).headers["location"]
    bad = client.post(url, data={**form, "expected_version": "2", "limit_usd": "nan"})
    assert "error=" in bad.headers["location"]
    assert "Change this agent" not in at("admin").get(url).text


def test_emergency_stop_and_release():
    client = at("admin")
    client.post(f"{ROOT}/switches", data={"what": "all:*", "active": "yes", "reason": "Odd output"})
    assert policy_engine.switch_on(1, "all") and "Odd output" in client.get(ROOT).text
    user()
    task = submit()
    drain()
    assert state(task["task_id"]) == "queued" and not mock.requests
    client.post(f"{ROOT}/switches", data={"what": "all:*", "active": "no", "reason": "Checked"})
    assert not policy_engine.switch_on(1, "all")
    assert client.post(f"{ROOT}/switches", data={"what": "gravity:*", "active": "yes",
                                                 "reason": "Why not"}).status_code == 400


def test_only_people_make_knowledge_active():
    client = at("admin")
    item = memory.propose(org_id=1, namespace="company", title="Fee page", body="Fees are on one page.",
                          fact_type="model_summary", source_kind="task", source_ref="1",
                          agent_key="chief_of_staff", task_id=None)
    assert "Fee page" in client.get(f"{ROOT}/knowledge?status=proposed").text
    client.post(f"{ROOT}/knowledge/{item['id']}", data={"accept": "yes", "fact_type": "verified_fact"})
    row = one("SELECT status, reviewed_by FROM agent_memory_items WHERE id = %s", (item["id"],))
    assert row["status"] == "active" and row["reviewed_by"]
    assert at("manager").post(f"{ROOT}/knowledge/{item['id']}", data={"accept": "no"}).status_code == 403
    policy = {"title": "Refund rule", "body": "A person decides every refund."}
    assert at("manager").post(f"{ROOT}/knowledge/new", data=policy).status_code == 403
    client.post(f"{ROOT}/knowledge/new", data=policy)
    assert "Refund rule" in client.get(f"{ROOT}/knowledge").text


def test_configuration_never_shows_a_secret(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "XAI_API_KEY", "SAAS_API_READ_SECRET", "GITHUB_AGENT_TOKEN"):
        monkeypatch.setenv(name, "sk-very-secret-value-123")
    client = at("owner")
    for path in (*PAGES, "/api/agent-tools", "/api/company/overview"):
        assert "very-secret" not in client.get(path).text, path
    monkeypatch.setenv("AGENT_MAX_CONCURRENCY", "lots")
    assert "AGENT_MAX_CONCURRENCY must be" in client.get(ROOT).text and config.integer(
        "AGENT_MAX_CONCURRENCY") == 4


def test_an_unreachable_saas_is_reported_not_guessed():
    text = at("owner").get(f"{ROOT}/saas").text
    assert "Not available" in text and "SAAS_API_BASE_URL" in text


def test_security_findings_become_tasks_once():
    client = at("admin")
    for _ in range(2):
        assert client.post(f"{ROOT}/findings").headers["location"].endswith("msg=tracked")
    from growth_api.app.agents.observability import FINDINGS
    assert one("SELECT count(*) AS n FROM agent_tasks")["n"] == len(FINDINGS)
