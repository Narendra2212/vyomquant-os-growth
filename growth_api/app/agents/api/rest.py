"""The JSON API. Same session, same-origin rule and roles as every other route in this app."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ...common import require_admin, require_editor, require_manager, require_owner, require_viewer
from ...db import one
from ...orgs import require_org
from .. import (approvals, lifecycle, observability, orchestrator, policy_engine, registry, service,
                task_instances, tool_registry, workflows)
from ..tools.common import plain

router = APIRouter(tags=["ai-company"])


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TaskIn(Body):
    objective: str = Field(min_length=5, max_length=6000)
    title: str = Field(default="", max_length=200)
    task_type: str = Field(default="", max_length=60)
    agent_key: str = Field(default="", max_length=60)
    acceptance: list[str] = Field(default_factory=list, max_length=10)
    inputs: dict[str, Any] = Field(default_factory=dict)
    risk: Literal["low", "medium", "high", "critical"] = "low"
    priority: Literal["low", "medium", "high", "critical"] = "medium"
    data_class: Literal["public", "internal", "confidential", "customer_sensitive",
                        "financial"] = "internal"
    idempotency_key: str | None = Field(default=None, min_length=4, max_length=120)


class CommandIn(Body):
    text: str = Field(min_length=3, max_length=3000)
    preview: bool = False


class ReasonIn(Body):
    reason: str = Field(min_length=3, max_length=500)


class NoteIn(Body):
    note: str = Field(default="", max_length=3000)


class AssignIn(ReasonIn):
    agent_key: str = Field(min_length=3, max_length=60)


class DecisionIn(Body):
    decision: Literal["approved", "rejected"]
    payload_hash: str = Field(min_length=64, max_length=64)
    comment: str = Field(default="", max_length=1000)


class AgentPatch(Body):
    expected_version: int = Field(ge=1)
    changes: dict[str, Any]


class SwitchIn(ReasonIn):
    scope: Literal["all", "emergency", "department", "agent", "tool", "provider", "workflow"]
    target: str = Field(default="*", max_length=80)
    active: bool


class WorkflowIn(Body):
    inputs: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, min_length=4, max_length=120)


def refuse(exc: Exception) -> HTTPException:
    """One mapping from the modules' errors to HTTP, shared with the pages."""
    if isinstance(exc, lifecycle.NotFound):
        return HTTPException(404, "There is no such task.")
    if isinstance(exc, service.TooMany):
        return HTTPException(429, str(exc))
    if isinstance(exc, orchestrator.RuntimeDisabled):
        return HTTPException(503, str(exc))
    if isinstance(exc, lifecycle.InvalidTransition):
        return HTTPException(409, str(exc))
    return HTTPException(400, str(exc))


ERRORS = (ValueError, service.TooMany, orchestrator.RuntimeDisabled, lifecycle.NotFound)


def _page(rows: list[dict], total: int, page: int, size: int) -> dict:
    return {"items": plain(rows), "total": total, "page": page, "page_size": size}


def _agent(org_id: int, key: str) -> dict:
    row = registry.get(org_id, key)
    if row is None:
        raise HTTPException(404, "There is no such agent.")
    return row


@router.get("/api/agents")
def agents(department: str = "", status: str = "", search: str = Query("", max_length=100),
           user=Depends(require_viewer)):
    rows = registry.listing(require_org(), department=department, status=status, search=search)
    return {"items": plain([{k: v for k, v in r.items() if k not in ("seed_hash", "prompt_hash")}
                            for r in rows]), "total": len(rows)}


@router.get("/api/agents/{key}")
def agent(key: str, user=Depends(require_viewer)):
    row = _agent(require_org(), key)
    return plain({**row, "newer_shipped_version": registry.newer_shipped(row),
                  "system_prompt": registry.prompt_for(row["id"], row["version"])
                  if user["role"] == "owner" else None, "versions": registry.versions(row["id"])})


@router.patch("/api/agents/{key}")
def change_agent(key: str, body: AgentPatch, user=Depends(require_owner)):
    """Only an owner changes what an agent may do. No agent can reach this route: it needs a
    person's session."""
    org = require_org()
    _agent(org, key)
    try:
        return plain(registry.update(org, key, user, body.changes,
                                     expected_version=body.expected_version))
    except registry.RegistryError as exc:
        raise HTTPException(409 if "since you opened" in str(exc) else 400, str(exc)) from None


@router.get("/api/agent-runs")
def runs(status: str = "", agent: str = "", page: int = Query(1, ge=1, le=10_000),
         page_size: int = Query(25, ge=1, le=100), user=Depends(require_viewer)):
    rows, total = service.runs(require_org(), status=status, agent=agent, page=page, size=page_size)
    return _page(rows, total, page, page_size)


@router.get("/api/agent-runs/{run_id}")
def run(run_id: int, user=Depends(require_viewer)):
    row = one("""SELECT r.id, r.task_id, r.attempt, r.previous_run_id, r.status, r.provider, r.model,
                        r.tier, r.steps, r.tool_calls, r.input_tokens, r.cached_tokens, r.output_tokens,
                        r.cost_usd, r.error_code, r.error_detail, r.output, r.created_at,
                        r.started_at, r.finished_at, a.data_class
                 FROM agent_runs r JOIN agent_tasks a ON a.task_id = r.task_id
                 WHERE r.id = %s AND r.org_id = %s""", (run_id, require_org()))
    if row is None:
        raise HTTPException(404, "There is no such run.")
    found = observability.timeline(row["task_id"])
    steps = [s for s in found["steps"] if s["run_id"] == run_id]
    calls = [c for c in found["calls"] if c["run_id"] == run_id]
    if not service.can_read(user, row["data_class"]):
        row["output"] = row["error_detail"] = None
        calls = [{**c, "args": None, "result": None, "error_detail": None} for c in calls]
        steps = [{**s, "detail": None} for s in steps]
    return plain({**row, "step_log": steps, "calls": calls})


@router.get("/api/agent-tasks")
def tasks(state: str = "", agent: str = "", department: str = "",
          search: str = Query("", max_length=100), page: int = Query(1, ge=1, le=10_000),
          page_size: int = Query(25, ge=1, le=100), user=Depends(require_viewer)):
    rows, total = service.tasks(require_org(), state=state, agent=agent, department=department,
                                text=search, page=page, size=page_size)
    return _page(rows, total, page, page_size)


@router.post("/api/agent-tasks", status_code=201)
def create_task(body: TaskIn, user=Depends(require_editor)):
    try:
        task, created = service.submit(require_org(), user, **body.model_dump(exclude={"acceptance"}),
                                       acceptance=body.acceptance or None, source="api")
    except ERRORS as exc:
        raise refuse(exc) from None
    return {"task_id": task["task_id"], "state": task["state"], "created": created,
            "link": f"/admin/company/activity/{task['task_id']}"}


@router.post("/api/agent-tasks/{task_id}/cancel")
def cancel(task_id: int, body: ReasonIn, user=Depends(require_manager)):
    try:
        return {"cancelled": task_instances.cancel(require_org(), task_id, user=user,
                                                   reason=body.reason)}
    except ERRORS as exc:
        raise refuse(exc) from None


@router.post("/api/agent-tasks/{task_id}/retry")
def retry(task_id: int, body: NoteIn, user=Depends(require_manager)):
    org = require_org()
    try:
        task = task_instances.retry(org, task_id, user=user, note=body.note)
    except ERRORS as exc:
        raise refuse(exc) from None
    orchestrator.dispatch(org)
    return {"task_id": task_id, "state": task["state"]}


@router.post("/api/agent-tasks/{task_id}/reassign")
def reassign(task_id: int, body: AssignIn, user=Depends(require_manager)):
    org = require_org()
    try:
        row = task_instances.reassign(org, task_id, body.agent_key, user=user, reason=body.reason)
    except ERRORS as exc:
        raise refuse(exc) from None
    orchestrator.dispatch(org)
    return {"task_id": task_id, "agent_key": row["agent_key"], "instance_key": str(row["instance_key"])}


@router.get("/api/approvals")
def list_approvals(status: str = "pending", risk: str = "", page: int = Query(1, ge=1, le=10_000),
                   page_size: int = Query(25, ge=1, le=100), user=Depends(require_manager)):
    rows = approvals.inbox(require_org(), status="" if status == "all" else status, risk=risk,
                           limit=page_size, offset=(page - 1) * page_size)
    return {"items": plain(rows), "page": page, "page_size": page_size}


@router.post("/api/approvals/{approval_id}/decision")
def decide(approval_id: int, body: DecisionIn, user=Depends(require_manager)):
    """Record this person's decision. The hash proves which request they read. The role each request
    needs is checked against the request itself."""
    if one("SELECT 1 FROM agent_approvals WHERE id = %s AND org_id = %s",
           (approval_id, require_org())) is None:
        raise HTTPException(404, "There is no such request.")
    try:
        row = approvals.decide(approval_id, user, body.decision, body.comment,
                               expected_hash=body.payload_hash)
    except approvals.ApprovalError as exc:
        raise HTTPException(409, str(exc)) from None
    orchestrator.handle_events()
    return {"id": row["id"], "status": row["status"]}


@router.get("/api/agent-tools")
def tools(user=Depends(require_viewer)):
    return {"items": [{
        "key": t.key, "purpose": t.purpose, "owner": t.owner, "version": t.version,
        "scopes": list(t.scopes), "mutates": t.mutates, "external": t.external,
        "category": t.category, "risk": t.risk, "min_autonomy": t.min_autonomy,
        "approval": "always" if t.approval == "always" else "by policy" if t.mutates else "none",
        "per_hour": t.per_hour, "timeout_seconds": t.timeout_seconds, "data_class": t.data_class,
        "customer_sensitive": t.customer_sensitive, "status": tool_registry.status(t),
        "missing": tool_registry.missing_config(t), "arguments": t.args}
        for t in tool_registry.all_tools().values()]}


@router.get("/api/agent-usage")
def usage(days: int = Query(30, ge=1, le=365), user=Depends(require_manager)):
    return plain(observability.usage(require_org(), days))


@router.get("/api/agent-metrics")
def agent_metrics(days: int = Query(30, ge=1, le=365), user=Depends(require_viewer)):
    return plain(observability.performance(require_org(), days))


@router.post("/api/company/command")
def company_command(body: CommandIn, user=Depends(require_editor)):
    org = require_org()
    try:
        return service.interpret(org, body.text) if body.preview else \
            service.command(org, user, body.text)
    except ERRORS as exc:
        raise refuse(exc) from None


@router.get("/api/company/overview")
def company_overview(user=Depends(require_viewer)):
    return service.overview(require_org(), user)


@router.get("/api/company/workflows")
def list_workflows(user=Depends(require_viewer)):
    return {"items": [{"key": w.key, "name": w.name, "purpose": w.purpose, "owner": w.owner,
                       "inputs": w.inputs, "required": list(w.required), "triggers": list(w.triggers),
                       "schedule": w.schedule, "gates": list(w.gates),
                       "steps": [{"key": s.key, "agent": s.agent, "title": s.title,
                                  "after": list(s.after), "runs": "code" if s.handler else "agent"}
                                 for s in w.steps]} for w in workflows.WORKFLOWS.values()]}


@router.post("/api/company/workflows/{key}", status_code=201)
def start_workflow(key: str, body: WorkflowIn, user=Depends(require_editor)):
    try:
        row, created = service.start(require_org(), user, key, body.inputs, body.idempotency_key)
    except ERRORS as exc:
        raise refuse(exc) from None
    return {"workflow_run_id": row["id"], "task_id": row["root_task_id"], "created": created}


@router.post("/api/company/switches")
def set_switch(body: SwitchIn, user=Depends(require_admin)):
    org = require_org()
    row = policy_engine.set_switch(org, body.scope, body.target, body.active, user=user,
                                   reason=body.reason)
    if not body.active:
        orchestrator.dispatch(org)
    return plain(row)
