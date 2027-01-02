"""Workflows: a root task and a graph of steps, each step a task with its own owner and instance.

A workflow is data (`catalog.py`). Steps that are arithmetic or lookups run code (`handlers.py`);
steps that need judgement run an agent. The root waits for its steps and sums them up in code, so a
workflow can never claim more than its steps achieved.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ...db import tone, tx
from .. import config, orchestrator, policy_engine, privacy, task_instances

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Step:
    key: str
    agent: str
    title: str
    objective: str
    acceptance: tuple[str, ...]
    after: tuple[str, ...] = ()
    handler: str | None = None            # set: run this function instead of a model
    when: str | None = None               # a CONDITIONS name, or "always"
    flags: tuple[str, ...] = ()
    tools: tuple[str, ...] | None = None  # narrows the agent's own list; never widens it
    data_class: str | None = None
    hours: float | None = None            # its own deadline


@dataclass(frozen=True, slots=True)
class Workflow:
    key: str
    name: str
    owner: str
    purpose: str
    steps: tuple[Step, ...]
    inputs: dict[str, str] = field(default_factory=dict)      # name -> what it is
    required: tuple[str, ...] = ()
    one_of: tuple[str, ...] = ()                              # at least one of these is needed
    triggers: tuple[str, ...] = ("command",)
    schedule: tuple[str, int, int] | None = None              # ("daily", 0, hour) or ("weekly", weekday, hour), UTC
    risk: str = "low"
    data_class: str = "internal"
    priority: str = "medium"
    version: int = 1
    hours: float = 72
    gates: tuple[str, ...] = ()                               # where a person decides, for the page


def has(step: str, *flags: str) -> Callable[[dict[str, dict]], bool]:
    """True when the named step set any of the flags."""
    return lambda results: bool(set(results.get(step, {}).get("flags") or ()) & set(flags))


CONDITIONS: dict[str, Callable[[dict[str, dict]], bool]] = {}

from . import catalog, handlers  # noqa: E402 - both need the classes above

HANDLERS = handlers.HANDLERS
WORKFLOWS: dict[str, Workflow] = {w.key: w for w in catalog.WORKFLOWS}


class WorkflowError(ValueError):
    pass


def start(org_id: int, key: str, inputs: dict[str, Any] | None = None, *, trigger: str = "command",
          dedupe_key: str | None = None, user: dict | None = None,
          entity: tuple[str, str] | None = None) -> tuple[dict, bool]:
    """(workflow run, started). The same dedupe key gives back the run it started the first time."""
    flow = WORKFLOWS.get(key)
    if flow is None:
        raise WorkflowError("No such workflow.")
    if not config.runtime_enabled():
        raise orchestrator.RuntimeDisabled()
    if policy_engine.switch_on(org_id, "workflow", key):
        raise WorkflowError("This workflow is stopped.")
    given = {k: v for k, v in (inputs or {}).items() if v not in (None, "")}
    unknown, missing = sorted(set(given) - set(flow.inputs)), sorted(set(flow.required) - set(given))
    if unknown:
        raise WorkflowError(f"{flow.name} does not take {unknown[0]}.")
    if missing:
        raise WorkflowError(f"{flow.name} needs: {', '.join(missing)}.")
    if flow.one_of and not set(flow.one_of) & set(given):
        raise WorkflowError(f"{flow.name} needs one of: {', '.join(flow.one_of)}.")
    if len(str(given)) > 20_000:
        raise WorkflowError("The inputs are too long.")
    import json

    with tx() as c:
        row = tone(c, """INSERT INTO agent_workflow_runs (org_id, workflow_key, version, trigger_kind,
                           dedupe_key, entity_kind, entity_id, inputs)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT (org_id, workflow_key, dedupe_key) WHERE dedupe_key IS NOT NULL
                           DO NOTHING RETURNING *""",
                   (org_id, key, flow.version, trigger, dedupe_key, *(entity or (None, None)),
                    json.dumps(privacy.redact(given)[0], default=str)))
        if row is None:
            return tone(c, """SELECT * FROM agent_workflow_runs WHERE org_id = %s AND workflow_key = %s
                              AND dedupe_key = %s""", (org_id, key, dedupe_key)), False
        common: dict[str, Any] = {
            "org_id": org_id, "workflow_run_id": row["id"], "risk": flow.risk, "inputs": given,
            "creator_id": user["id"] if user else None, "source": f"workflow:{key}",
            "priority": flow.priority}
        budget = config.money("AGENT_DEFAULT_RUN_BUDGET_USD") * 2
        root, _ = task_instances.create(
            c, title=flow.name, objective=flow.purpose, agent_key=flow.owner, mode="rollup",
            handler="rollup", acceptance=["Every step has ended and its outcome is reported"],
            step_key="root", hold="Waiting for its steps.", deadline_hours=flow.hours,
            data_class=flow.data_class, budget=budget * (len(flow.steps) + 1), **common)
        made: dict[str, int] = {}
        for step in flow.steps:
            task, _ = task_instances.create(
                c, title=f"{flow.name}: {step.title}", objective=step.objective, agent_key=step.agent,
                acceptance=list(step.acceptance), parent=root, step_key=step.key,
                mode="deterministic" if step.handler else "model", handler=step.handler,
                condition=step.when, decision_flags=step.flags,
                tool_grants=sorted({*step.tools, *_ALWAYS}) if step.tools is not None else None,
                data_class=step.data_class or flow.data_class, budget=budget,
                deadline_hours=step.hours or flow.hours,
                depends_on=[made[k] for k in step.after], **common)
            made[step.key] = task["task_id"]
        row = tone(c, "UPDATE agent_workflow_runs SET root_task_id = %s WHERE id = %s RETURNING *",
                   (root["task_id"], row["id"]))
    orchestrator.dispatch(org_id)
    return row, True


_ALWAYS = ("company.submit_result", "company.request_human", "company.read_task",
           "company.save_document", "company.read_document", "knowledge.search")


def problems() -> list[str]:
    """Defects in the catalogue. Empty in a healthy build; tests assert it."""
    from .. import definitions

    out = []
    for flow in WORKFLOWS.values():
        keys = [s.key for s in flow.steps]
        try:
            orchestrator.check_graph({s.key: list(s.after) for s in flow.steps})
        except orchestrator.PlanError as exc:
            out.append(f"{flow.key}: {exc}")
        seen: set[str] = set()
        for step in flow.steps:
            if not set(step.after) <= seen:
                out.append(f"{flow.key}.{step.key}: listed before a step it follows")
            seen.add(step.key)
            agent = definitions.BY_KEY.get(step.agent)
            if agent is None:
                out.append(f"{flow.key}.{step.key}: no agent {step.agent}")
            elif step.tools and not set(step.tools) <= set(agent.config()["tools"]):
                extra = sorted(set(step.tools) - set(agent.config()["tools"]))
                out.append(f"{flow.key}.{step.key}: {step.agent} may not use {extra[0]}")
            if step.when not in (None, "always") and step.when not in CONDITIONS:
                out.append(f"{flow.key}.{step.key}: unknown condition {step.when}")
            if step.handler and step.handler not in HANDLERS:
                out.append(f"{flow.key}.{step.key}: unknown handler {step.handler}")
        if len(set(keys)) != len(keys) or flow.owner not in definitions.BY_KEY:
            out.append(f"{flow.key}: repeated step or unknown owner")
        if not set(flow.required) <= set(flow.inputs):
            out.append(f"{flow.key}: requires an input it does not declare")
    return out


# ----------------------------------------------------------------------------- schedules and triggers

def due(flow: Workflow, now: datetime) -> str | None:
    """The dedupe key of the occurrence that is due, or None. One occurrence is tried for six hours,
    so a host that was down overnight does not produce a stale morning briefing at noon."""
    if flow.schedule is None:
        return None
    every, weekday, hour = flow.schedule
    at = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if every == "weekly" and now.weekday() != weekday:
        return None
    return f"schedule:{at:%Y-%m-%d}" if at <= now < at + timedelta(hours=6) else None


def start_due(now: datetime | None = None) -> int:
    from . import triggers

    now = now or datetime.now(timezone.utc)
    started = 0
    for org in tq_orgs():
        for flow in WORKFLOWS.values():
            key = due(flow, now)
            if key and not policy_engine.switch_on(org, "workflow", flow.key):
                started += _try(org, flow.key, {}, trigger="schedule", dedupe_key=key)
        started += triggers.check(org, now)
    return started


def _try(org_id: int, key: str, inputs: dict, **kw: Any) -> int:
    try:
        return int(start(org_id, key, inputs, **kw)[1])
    except (WorkflowError, task_instances.TaskError) as exc:
        log.warning("workflow %s did not start: %s", key, exc)
        return 0


def tq_orgs() -> list[int]:
    """Organisations whose agents have been set up."""
    from ...db import q

    return [r["org_id"] for r in q("SELECT DISTINCT org_id FROM agent_definitions ORDER BY org_id")]


def recent(org_id: int, *, key: str = "", status: str = "", limit: int = 50, offset: int = 0) -> list:
    from ...db import q

    return q("""SELECT w.*, t.title,
                  (SELECT count(*) FROM agent_tasks a WHERE a.workflow_run_id = w.id
                     AND a.step_key <> 'root') AS steps,
                  (SELECT count(*) FROM agent_tasks a WHERE a.workflow_run_id = w.id
                     AND a.step_key <> 'root' AND a.finished_at IS NOT NULL) AS ended
                FROM agent_workflow_runs w LEFT JOIN tasks t ON t.id = w.root_task_id
                WHERE w.org_id = %s AND (%s = '' OR w.workflow_key = %s) AND (%s = '' OR w.status = %s)
                ORDER BY w.id DESC LIMIT %s OFFSET %s""",
             (org_id, key, key, status, status, limit, offset))


__all__ = ["CONDITIONS", "HANDLERS", "WORKFLOWS", "Step", "Workflow", "WorkflowError", "has",
           "problems", "recent", "start", "start_due"]
