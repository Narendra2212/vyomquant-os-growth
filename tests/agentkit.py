"""Shared set-up for the AI Company OS tests. No provider, payment, exchange or SaaS is ever called:
models are scripted, and a socket guard fails any test that tries to leave the machine."""
from __future__ import annotations

import os
import socket

os.environ.setdefault("GROWTH_DB_URL", "postgresql://growth:growth@127.0.0.1:5433/growth")
os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("PUBLIC_BASE_URL", "http://testserver")

import pytest  # noqa: E402

from growth_api.app import auth, jobs, migrate  # noqa: E402
from growth_api.app.agents import lifecycle, orchestrator, registry  # noqa: E402
from growth_api.app.agents.providers import mock  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

TABLES = ("agent_events, agent_feed_cursors, agent_provider_health, agent_provider_usage, "
          "agent_evaluations, agent_artifacts, agent_memory_items, agent_tool_calls, "
          "agent_approvals, agent_run_steps, agent_runs, agent_assignments, agent_instances, "
          "agent_tasks, agent_workflow_runs, agent_kill_switches, agent_definition_versions, "
          "agent_definitions, tasks, jobs, notifications, sessions, audit_log, product_events, "
          "payments, drafts, contacts, suppression, reconciliation_divergences, "
          "crypto_news_stories, users")
FLAGS = {"AGENT_RUNTIME_ENABLED": "true", "AGENT_EXECUTION_ENABLED": "true",
         "AGENT_MOCK_PROVIDER": "true"}
OUTSIDE = ("ANTHROPIC_API_KEY", "XAI_API_KEY", "SAAS_API_BASE_URL", "SAAS_API_READ_SECRET",
           "GITHUB_AGENT_TOKEN", "GITHUB_AGENT_REPOSITORIES", "RAZORPAY_READ_KEY_ID",
           "RAZORPAY_READ_KEY_SECRET", "AGENT_WEB_ALLOWED_HOSTS", "AGENT_SCHEDULES_ENABLED",
           "SAAS_READONLY_DSN")


@pytest.fixture(scope="session", autouse=True)
def schema():
    migrate.run()


@pytest.fixture(autouse=True)
def clean(monkeypatch, schema):
    q(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    q("""DELETE FROM agent_policy_versions WHERE version > 1""")
    for name in OUTSIDE:
        monkeypatch.delenv(name, raising=False)
    for name, value in FLAGS.items():
        monkeypatch.setenv(name, value)
    real = socket.socket.connect

    def local_only(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError("a test tried to open an outside connection")
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    mock.reset()
    registry.seed(1)
    token = auth.CURRENT_USER.set(None)
    yield
    auth.CURRENT_USER.reset(token)
    mock.reset()


def user(role: str = "owner", name: str | None = None, org: int = 1) -> dict:
    name = name or role.capitalize()
    have = one("SELECT id, email, name, role, org_id FROM users WHERE name = %s", (name,))
    return have or one("""INSERT INTO users (email, name, role, org_id, password_hash)
                  VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
               (f"{name.lower().replace(' ', '.')}@example.test", name, role, org))


def drain(limit: int = 200) -> None:
    """Run queued jobs, including delayed ones, until nothing is left to do."""
    jobs.register_handlers()
    for _ in range(limit):
        row = one("""UPDATE jobs SET status = 'running' WHERE id = (SELECT id FROM jobs
                     WHERE status = 'queued' AND kind = 'agent_run' ORDER BY id LIMIT 1)
                     RETURNING *""")
        if row is None:
            if not orchestrator.handle_events() and not one(
                    "SELECT 1 FROM jobs WHERE status = 'queued' AND kind = 'agent_run'"):
                return
            continue
        jobs.HANDLERS["agent_run"](row)
        q("UPDATE jobs SET status = 'done' WHERE id = %s", (row["id"],))
    raise AssertionError("the agents never came to rest")


def result(criteria: list[str], *, tool: str = "knowledge__search", status: str = "completed",
           flags: list[str] | None = None, **over) -> tuple[str, dict]:
    """A submit_result call that passes the checks when `tool` really was called."""
    met = status == "completed"
    args = {"status": status, "summary": "The work was done and checked against the sources.",
            "criteria": [{"criterion": c, "met": met, "evidence": tool} for c in criteria],
            "evidence": [{"claim": "The search result", "kind": "tool_result", "reference": tool}],
            "statements": [], "recommendations": []}
    if flags:
        args["flags"] = flags
    return "company__submit_result", {**args, **over}


SEARCH = ("knowledge__search", {"query": "product facts"})


def finish(request):
    """A scripted turn for any task: look something up, then answer every criterion listed."""
    def turn(req):
        text = req.messages[0]["text"]
        if req.tools and req.tools[0]["name"] == "review__verdict":
            return "review__verdict", {"verdict": "pass", "problems": [], "note": "Checked."}
        if len(req.messages) == 1:
            return SEARCH
        part = text.split("## Acceptance criteria")[1].split("\n\n")[0]
        criteria = [line.split(". ", 1)[1] for line in part.strip().splitlines() if ". " in line]
        return result(criteria, **(request or {}))
    return turn


def state(task_id: int) -> str:
    return lifecycle.get(task_id)["state"]


def submit(text: str = "Write the weekly note about the product.", *, agent: str = "chief_of_staff",
           by: dict | None = None, **kw) -> dict:
    return orchestrator.submit(1, objective=text, agent_key=agent, user=by or one(
        "SELECT * FROM users WHERE role = 'owner' LIMIT 1") or user(), **kw)[0]
