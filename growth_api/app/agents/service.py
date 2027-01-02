"""What the API and the pages share: reading, intake with limits, and reading a command.

Roles: viewers read; editors ask for work; managers steer it; admins stop, start and approve; owners
change what an agent is allowed to do. Work on customer, financial or confidential data shows its
content to managers and above, and its existence and state to everyone.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any

from ..auth import ROLE_RANK
from ..db import one, q
from . import config, dispatcher, lifecycle, orchestrator, policy_engine, privacy, workflows
from .tool_registry import ToolFailure
from .tools import metrics, saas_client
from .tools.common import plain

SUBMITS_PER_HOUR = 60
PAGE = 25
ACTIVE = ("created", "classified", "assigned", "queued", "planning", "executing", "verifying",
          "retry_wait", "blocked")


class TooMany(RuntimeError):
    pass


def can_read(user: dict, data_class: str) -> bool:
    if privacy.CLASSES.index(data_class) <= privacy.CLASSES.index("internal"):
        return True
    return ROLE_RANK[user["role"]] >= ROLE_RANK["manager"]


# ----------------------------------------------------------------------------- intake

def limit(user: dict) -> None:
    n = one("""SELECT count(*) AS n FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
               WHERE t.created_by = %s AND a.parent_task_id IS NULL
                 AND a.created_at > now() - interval '1 hour'""", (user["id"],))["n"]
    if n >= SUBMITS_PER_HOUR:
        raise TooMany(f"You have asked for {SUBMITS_PER_HOUR} tasks in an hour. Try again later.")


def submit(org_id: int, user: dict, **fields: Any) -> tuple[dict, bool]:
    limit(user)
    if "notes_from_people" in (fields.get("inputs") or {}):
        raise ValueError("notes_from_people is filled in by the retry form, not by a request.")
    return orchestrator.submit(org_id, user=user, **fields)


def start(org_id: int, user: dict, key: str, inputs: dict, dedupe_key: str | None = None):
    limit(user)
    return workflows.start(org_id, key, inputs, user=user, dedupe_key=dedupe_key)


#: A phrase that starts a workflow. Only clear requests match; everything else becomes a task.
_FLOWS: tuple[tuple[str, str], ...] = (
    ("daily_briefing", r"\b(daily|morning|today'?s) (brief|briefing|report|summary)\b"),
    ("weekly_report", r"\bweekly (executive |company )?(report|review|summary)\b"),
    ("weekly_finance", r"\b(weekly )?finance report\b"),
    ("payment_discrepancy", r"\b(reconcile|payment (discrepanc|mismatch|difference))"),
    ("trading_incident", r"\b(trading|execution|exchange) (incident|outage|failure)\b"),
    ("security_incident", r"\b(security (incident|breach)|data (leak|breach))\b"),
    ("seo_audit", r"\b(seo|search) audit\b"),
    ("churn_review", r"\bchurn (review|report|alert)"),
    ("onboarding_review", r"\b(onboarding|activation) (review|report|funnel)\b"),
    ("crypto_news_campaign", r"\b(news|story) (campaign|content|post)\b"),
    ("partner_leads", r"\bqualify .*leads\b"),
    ("agent_quality", r"\bagent (quality|cost|performance) (review|report)\b"),
)
#: Where the text of the command goes when a workflow needs it.
_TEXT_INPUT = {"trading_incident": "what", "security_incident": "report",
               "crypto_news_campaign": "topic"}
_QUESTIONS: tuple[tuple[str, str], ...] = (
    ("approvals", r"(what|anything|which|show|list).*(approv|decision|waiting for me)"),
    ("spend", r"(how much|what|show).*(spen[dt]|cost|budget)"),
    ("running", r"(what|who|show|list).*(running|working on|in progress|busy|doing)"),
    ("stuck", r"(what|which|show|list|anything).*(fail|stuck|blocked|need(s)? (me|a person|help))"),
    ("figures", r"(how many|show|what).*(sign-?ups?|subscri|customers|payments|revenue|figures)"),
)
#: Things no agent can do. The task is still accepted, as preparation for a person.
_RESERVED = re.compile(
    r"\b(refund|pay ?out|withdraw|transfer|wire|place (an )?order|close (all )?positions?|leverage"
    r"|deploy|roll ?back|merge|suspend|delete .*account|fire |hire |sign the|file the"
    r"|send (an )?email to (all|every))", re.I)


def interpret(org_id: int, text: str) -> dict[str, Any]:
    """What a command would do, decided by rules so the same words always mean the same thing."""
    clean = " ".join(text.split())
    low = clean.lower()
    for name, pattern in _QUESTIONS:
        if re.search(pattern, low) and (low.endswith("?") or len(low.split()) <= 9):
            return {"kind": "question", "question": name}
    for key, pattern in _FLOWS:
        flow = workflows.WORKFLOWS[key]
        if re.search(pattern, low):
            inputs = {_TEXT_INPUT[key]: clean[:1500]} if key in _TEXT_INPUT else {}
            if set(flow.required) <= set(inputs):
                return {"kind": "workflow", "workflow": key, "name": flow.name,
                        "purpose": flow.purpose, "steps": len(flow.steps), "inputs": inputs,
                        "gates": list(flow.gates), "note": ""}
    choice = dispatcher.choose(org_id, text=clean)
    row = one("SELECT name, mission FROM agent_definitions WHERE org_id = %s AND agent_key = %s",
              (org_id, choice.agent_key))
    return {"kind": "task", "agent_key": choice.agent_key,
            "agent": row["name"] if row else choice.agent_key,
            "mission": row["mission"] if row else "", "reason": choice.reason,
            "note": "No agent can do this itself. It will prepare the facts and the steps for a "
                    "person." if _RESERVED.search(clean) else ""}


def command(org_id: int, user: dict, text: str) -> dict[str, Any]:
    """Read a command and carry it out: answer, start a workflow, or create a task."""
    plan = interpret(org_id, text)
    if plan["kind"] == "question":
        return {**plan, **answer(org_id, user, plan["question"])}
    if plan["kind"] == "workflow":
        row, created = start(org_id, user, plan["workflow"], plan["inputs"])
        return {**plan, "task_id": row["root_task_id"], "created": created,
                "link": f"/admin/company/activity/{row['root_task_id']}"}
    task, created = submit(org_id, user, objective=" ".join(text.split()))
    return {**plan, "task_id": task["task_id"], "created": created,
            "link": f"/admin/company/activity/{task['task_id']}"}


def answer(org_id: int, user: dict, name: str) -> dict[str, Any]:
    """Answers read from the database. No model is asked, so nothing can be made up."""
    from . import observability

    if name == "approvals":
        n = one("""SELECT count(*) AS n FROM agent_approvals WHERE org_id = %s AND status = 'pending'
                   AND expires_at > now()""", (org_id,))["n"]
        return {"answer": f"{n} requests are waiting for a decision.",
                "link": "/admin/company/approvals", "source": "agent_approvals"}
    if name == "spend":
        found = observability.usage(org_id, 30)
        return {"answer": f"Agents have spent ${found['today_usd']:.2f} of ${found['daily_budget_usd']}"
                          f" today and ${found['month_usd']:.2f} of ${found['monthly_budget_usd']} "
                          "this month, estimated from published rates.",
                "link": "/admin/company/intelligence", "source": "agent_provider_usage"}
    if name in ("running", "stuck"):
        states = ACTIVE if name == "running" else ("needs_human", "failed", "expired")
        rows = q("""SELECT a.task_id, t.title, a.state FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                    WHERE a.org_id = %s AND a.state = ANY(%s) AND a.step_key IS DISTINCT FROM 'root'
                    ORDER BY a.updated_at DESC LIMIT 10""", (org_id, list(states)))
        head = ("Nothing is running." if name == "running" else "Nothing needs help.") if not rows \
            else f"{len(rows)} tasks" + (" (the latest 10)" if len(rows) == 10 else "") + ":"
        return {"answer": head, "items": [f"#{r['task_id']} {r['title']}: "
                                          f"{r['state'].replace('_', ' ')}" for r in rows],
                "link": "/admin/company/activity", "source": "agent_tasks"}
    if not can_read(user, "financial"):
        return {"answer": "Company figures are visible to managers and above.", "link": "",
                "source": ""}
    from .workflows.handlers import describe

    return {"answer": "The last 7 days:", "items": [describe(m) for m in metrics.company(org_id, 7)],
            "link": "/admin/company", "source": "see each figure"}


# ----------------------------------------------------------------------------- reading

def tasks(org_id: int, *, state: str = "", agent: str = "", department: str = "", text: str = "",
          page: int = 1, size: int = PAGE) -> tuple[list[dict], int]:
    """Agent tasks with their current owner. `state` also takes open, waiting and ended."""
    groups = {"open": list(ACTIVE) + ["awaiting_approval", "needs_human"],
              "waiting": ["awaiting_approval", "needs_human"], "ended": sorted(lifecycle.TERMINAL)}
    states = groups.get(state, [state] if state else list(lifecycle.ALLOWED))
    like = "%" + text.replace("\\", "").replace("%", "").replace("_", r"\_") + "%"
    where = """FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
               LEFT JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
               LEFT JOIN agent_definitions d ON d.id = i.definition_id
               WHERE a.org_id = %s AND a.state = ANY(%s) AND (%s = '' OR i.agent_key = %s)
                 AND (%s = '' OR d.department = %s)
                 AND (%s = '' OR t.title ILIKE %s OR a.task_id::text = %s)"""
    args = (org_id, states, agent, agent, department, department, text, like, text)
    total = one(f"SELECT count(*) AS n {where}", args)["n"]
    rows = q(f"""SELECT a.task_id, t.title, a.task_type, a.state, a.state_reason, a.risk, a.data_class,
                        a.parent_task_id, a.step_key, a.workflow_run_id, a.spent_usd, a.created_at,
                        a.updated_at, a.execution_mode, t.priority, i.agent_key, i.instance_key,
                        i.assignment_reason, i.definition_version, d.name AS agent_name, d.department
                 {where} ORDER BY a.updated_at DESC, a.task_id DESC LIMIT %s OFFSET %s""",
             (*args, size, (max(1, page) - 1) * size))
    return rows, total


def runs(org_id: int, *, status: str = "", agent: str = "", page: int = 1,
         size: int = PAGE) -> tuple[list[dict], int]:
    where = """FROM agent_runs r JOIN agent_instances i ON i.id = r.instance_id
               WHERE r.org_id = %s AND (%s = '' OR r.status = %s) AND (%s = '' OR i.agent_key = %s)"""
    args = (org_id, status, status, agent, agent)
    total = one(f"SELECT count(*) AS n {where}", args)["n"]
    rows = q(f"""SELECT r.id, r.task_id, r.attempt, r.previous_run_id, r.status, r.provider, r.model,
                        r.steps, r.tool_calls, r.input_tokens, r.output_tokens, r.cost_usd,
                        r.error_code, r.created_at, r.started_at, r.finished_at, i.agent_key,
                        i.instance_key {where} ORDER BY r.id DESC LIMIT %s OFFSET %s""",
             (*args, size, (max(1, page) - 1) * size))
    return rows, total


def overview(org_id: int, user: dict) -> dict[str, Any]:
    counts = {r["state"]: r["n"] for r in q(
        """SELECT state, count(*) AS n FROM agent_tasks WHERE org_id = %s
           AND (finished_at IS NULL OR finished_at > now() - interval '7 days') GROUP BY state""",
        (org_id,))}
    waiting = one("""SELECT count(*) AS n FROM agent_approvals WHERE org_id = %s
                     AND status = 'pending' AND expires_at > now()""", (org_id,))["n"]
    agents = one("""SELECT count(*) AS total, count(*) FILTER (WHERE status = 'active') AS active
                    FROM agent_definitions WHERE org_id = %s""", (org_id,))
    return plain({
        "runtime_enabled": config.runtime_enabled(), "execution_enabled": config.execution_enabled(),
        "schedules_enabled": config.flag("AGENT_SCHEDULES_ENABLED"),
        "mock_provider": config.flag("AGENT_MOCK_PROVIDER"), "problems": config.problems(),
        "stops": [s for s in policy_engine.switches(org_id) if s["active"]],
        "task_states": counts, "approvals_waiting": waiting, "agents": agents,
        "metrics": metrics.company(org_id, 7) if can_read(user, "financial") else None})


_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def saas(path: str, **params: Any) -> dict[str, Any]:
    """A SaaS reading for a page: short timeout, kept for a minute, and an honest gap on failure."""
    key = f"{path}?{sorted(params.items())}"
    with _lock:
        held = _cache.get(key)
    if held and held[0] > time.monotonic():
        return held[1]
    try:
        reply = saas_client.request(path, params, timeout=5)
        out = {"data": reply["data"], "as_of": reply.get("as_of", ""), "gaps": reply.get("gaps", [])}
    except ToolFailure as exc:
        out = {"data": None, "as_of": "", "gaps": [str(exc)]}
        if exc.code == "not_configured":
            out["gaps"] = [f"{exc} It needs {' and '.join(saas_client.REQUIRES)}."]
            return out
    with _lock:
        _cache[key] = (time.monotonic() + 60, out)
    return out
