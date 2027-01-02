"""Work that spans tasks: intake, child tasks, starting runs, and reacting to what finished.

Nothing here calls a model. Three ideas carry it: `dispatch` is the only place that starts runs;
`handle_events` reads the outbox and is safe to repeat; `sweep` finds whatever a crash left behind.
"""
from __future__ import annotations

import json
import logging
import random
from datetime import timedelta
from typing import Any

from .. import jobs
from ..db import one, q, tone, tq, tx
from . import (approvals, config, definitions, dispatcher, lifecycle, observability, policy_engine,
               privacy, schemas, task_instances)
from .tool_registry import Context

log = logging.getLogger(__name__)
JOB = "agent_run"
LIVE = ("queued", "running", "waiting_approval", "waiting_children")


class PlanError(ValueError):
    pass


class RuntimeDisabled(RuntimeError):
    def __init__(self) -> None:
        super().__init__("The AI Company OS is switched off. Set AGENT_RUNTIME_ENABLED to true.")


# ----------------------------------------------------------------------------- intake

def submit(org_id: int, *, objective: str, title: str = "", task_type: str = "", agent_key: str = "",
           user: dict | None = None, source: str = "command", acceptance: list[str] | None = None,
           inputs: dict | None = None, risk: str = "low", data_class: str = "internal",
           idempotency_key: str | None = None, priority: str = "medium") -> tuple[dict, bool]:
    """One request becomes one task with one owner. Sending the same request again while the first is
    open returns the first."""
    if not config.runtime_enabled():
        raise RuntimeDisabled()
    clean = " ".join(objective.split())
    with tx() as c:
        tq(c, "SELECT pg_advisory_xact_lock(hashtext('agent_intake'), %s::int)", (org_id,))
        if idempotency_key is None:
            same = tone(c, """SELECT * FROM agent_tasks WHERE org_id = %s AND objective = %s
                              AND parent_task_id IS NULL AND finished_at IS NULL
                              ORDER BY task_id DESC LIMIT 1""",
                        (org_id, privacy.redact_text(clean)[0]))
            if same:
                return same, False
        choice = dispatcher.choose(org_id, text=f"{title} {clean}", task_type=task_type,
                                   agent_key=agent_key)
        task, created = task_instances.create(
            c, org_id=org_id, title=title or clean[:120], objective=clean, task_type=task_type,
            agent_key=agent_key, creator_id=user["id"] if user else None, source=source,
            acceptance=acceptance or task_instances.default_acceptance(choice.agent_key),
            inputs=inputs, risk=risk, data_class=data_class, priority=priority,
            dedupe_key=f"intake:{idempotency_key}" if idempotency_key else None)
    dispatch(org_id)
    return lifecycle.get(task["task_id"], org_id), created


# ----------------------------------------------------------------------------- child tasks

def check_graph(nodes: dict[str, list[str]]) -> list[str]:
    """An order in which every node follows what it depends on, or a PlanError."""
    for key, needs in nodes.items():
        for need in needs:
            if need not in nodes:
                raise PlanError(f"{key} depends on {need}, which is not in the plan.")
    order: list[str] = []
    while len(order) < len(nodes):
        ready = [k for k in nodes if k not in order and all(n in order for n in nodes[k])]
        if not ready:
            raise PlanError("The plan goes round in a circle.")
        order += ready
    return order


def create_children(ctx: Context, plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate a model's plan and create it whole. Repeating the same plan returns the same tasks."""
    parent = one("SELECT * FROM agent_tasks WHERE task_id = %s", (ctx.task["task_id"],))
    keys = [step["key"] for step in plan]
    if len(set(keys)) != len(keys):
        raise PlanError("Two tasks in the plan share a key.")
    existing = {r["step_key"] for r in q("SELECT step_key FROM agent_tasks WHERE parent_task_id = %s",
                                         (parent["task_id"],))}
    limit = config.integer("AGENT_MAX_CHILDREN_PER_TASK")
    if len(existing | set(keys)) > limit:
        raise PlanError(f"A task can have at most {limit} child tasks.")
    if parent["depth"] + 1 > config.integer("AGENT_MAX_CHILD_DEPTH"):
        raise PlanError("Tasks are nested too deeply. Do this work yourself or ask a person.")
    order = check_graph({s["key"]: list(s["depends_on"]) for s in plan})
    for step in plan:
        row = one("SELECT status, department FROM agent_definitions WHERE org_id = %s AND agent_key = %s",
                  (ctx.org_id, step["agent_key"]))
        if row is None or row["status"] != "active":
            raise PlanError(f"{step['agent_key']} is not an active agent.")
        if step["agent_key"] == ctx.agent_key:
            raise PlanError("Do your own part of the work yourself.")
    left = parent["budget_usd"] - parent["spent_usd"]
    if left <= 0:
        raise PlanError("There is no budget left for child tasks.")
    share = left / (len(plan) + 1)
    by_key = {step["key"]: step for step in plan}
    made: dict[str, dict] = {}
    with tx() as c:
        for key in order:
            step = by_key[key]
            made[key], _ = task_instances.create(
                c, org_id=ctx.org_id, title=step["title"], objective=step["objective"],
                agent_key=step["agent_key"], creator_id=one(
                    "SELECT created_by FROM tasks WHERE id = %s", (parent["task_id"],))["created_by"],
                source=f"agent:{ctx.agent_key}", acceptance=step["acceptance"],
                inputs={"parent_objective": parent["objective"][:1500]}, parent=parent,
                risk=parent["risk"], data_class=parent["data_class"], step_key=key, budget=share,
                dedupe_key=f"child:{parent['task_id']}:{key}",
                depends_on=[made[d]["task_id"] for d in step["depends_on"]])
    dispatch(ctx.org_id)
    return [{"key": k, "task_id": made[k]["task_id"], "agent_key": by_key[k]["agent_key"]}
            for k in order]


def children(task_id: int) -> list[dict]:
    return q("""SELECT a.task_id, a.step_key, a.state, a.state_reason, a.outcome, a.verification,
                       a.condition, t.title, i.agent_key, a.handler, a.execution_mode
                FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                LEFT JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                WHERE a.parent_task_id = %s ORDER BY a.task_id""", (task_id,))


# ----------------------------------------------------------------------------- starting runs

def dispatch(org_id: int) -> list[int]:
    """Give queued tasks a run, within the concurrency limits. Returns the run ids started."""
    if not config.execution_enabled():
        return []
    started = []
    with tx() as c:
        tq(c, "SELECT pg_advisory_xact_lock(hashtext('agent_dispatch'), %s::int)", (org_id,))
        active = tone(c, """SELECT count(*) AS n FROM agent_runs WHERE org_id = %s
                            AND status IN ('queued', 'running')""", (org_id,))["n"]
        room = config.integer("AGENT_MAX_CONCURRENCY") - active
        if room <= 0:
            return []
        for task in tq(c, """SELECT a.*, i.id AS instance_id, i.agent_key FROM agent_tasks a
                             JOIN tasks t ON t.id = a.task_id
                             JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                             WHERE a.org_id = %s AND a.state = 'queued'
                               AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.task_id = a.task_id
                                               AND r.status = ANY(%s))
                             ORDER BY array_position(ARRAY['critical','high','medium','low'],
                                                     t.priority), a.task_id
                             LIMIT 100 FOR UPDATE OF a SKIP LOCKED""", (org_id, list(LIVE))):
            if room <= 0:
                break
            definition = tone(c, """SELECT * FROM agent_definitions WHERE org_id = %s
                                    AND agent_key = %s""", (org_id, task["agent_key"]))
            if policy_engine.halted(org_id, definition) or workflow_stopped(task):
                continue
            busy = tone(c, """SELECT count(*) AS n FROM agent_runs r
                              JOIN agent_instances i ON i.id = r.instance_id
                              WHERE i.org_id = %s AND i.agent_key = %s
                                AND r.status IN ('queued', 'running')""",
                        (org_id, task["agent_key"]))["n"]
            if busy >= definition["config"]["limits"]["concurrency"]:
                continue
            last = tone(c, """SELECT id, attempt FROM agent_runs WHERE task_id = %s
                              ORDER BY attempt DESC LIMIT 1""", (task["task_id"],))
            run = tone(c, """INSERT INTO agent_runs (org_id, task_id, instance_id, attempt,
                                                     previous_run_id, policy_version, deadline_at)
                             VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                       (org_id, task["task_id"], task["instance_id"],
                        last["attempt"] + 1 if last else 1, last["id"] if last else None,
                        policy_engine.policy_version(org_id), task["deadline_at"]))
            _job(c, org_id, run["id"])
            started.append(run["id"])
            room -= 1
    return started


def workflow_stopped(task: dict) -> bool:
    if not task["workflow_run_id"]:
        return False
    row = one("SELECT workflow_key FROM agent_workflow_runs WHERE id = %s", (task["workflow_run_id"],))
    return policy_engine.switch_on(task["org_id"], "workflow", row["workflow_key"])


def _job(c, org_id: int, run_id: int, delay: int = 0) -> None:
    """Queue the run in the existing `jobs` table, in the caller's transaction."""
    tq(c, """INSERT INTO jobs (org_id, kind, payload, max_attempts, run_after)
             SELECT %s, %s, %s, 5, now() + make_interval(secs => %s)
             WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE kind = %s AND status = 'queued'
                                 AND (payload->>'run_id')::bigint = %s)""",
       (org_id, JOB, json.dumps({"run_id": run_id}), delay, JOB, run_id))


def resume(run_id: int, *, delay: int = 0) -> bool:
    """Queue a run that was waiting. False when it is no longer waiting."""
    with tx() as c:
        run = tone(c, """UPDATE agent_runs SET status = 'queued' WHERE id = %s
                         AND status IN ('waiting_approval', 'waiting_children', 'queued')
                         RETURNING org_id""", (run_id,))
        if run:
            _job(c, run["org_id"], run_id, delay)
    return run is not None


# ----------------------------------------------------------------------------- reacting

def handle_events(limit: int = 200) -> int:
    """React to the outbox. Each reaction checks current state, so a repeat changes nothing."""
    handled = 0
    for event in q("""SELECT * FROM agent_events WHERE needs_handling AND handled_at IS NULL
                      AND attempts < 10 ORDER BY id LIMIT %s""", (limit,)):
        q("UPDATE agent_events SET attempts = attempts + 1 WHERE id = %s", (event["id"],))
        try:
            _react(event)
        except Exception:  # noqa: BLE001 - one bad event must not hold back the rest
            log.exception("agent event %s failed", event["id"])
            continue
        q("UPDATE agent_events SET handled_at = now() WHERE id = %s", (event["id"],))
        handled += 1
    return handled


def _react(event: dict) -> None:
    if event["kind"] in ("approval_approved", "approval_rejected"):
        resume(event["run_id"])
        return
    if event["kind"] == "approval_requested":
        observability.tell_approvers(event["detail"]["approval_id"])
        return
    task = one("SELECT * FROM agent_tasks WHERE task_id = %s", (event["task_id"],))
    if task is None or event["to_state"] is None:
        return
    if event["to_state"] in lifecycle.TERMINAL and task["state"] in lifecycle.TERMINAL:
        _release_dependents(task)
        if task["parent_task_id"]:
            _wake_parent(task["parent_task_id"])
        if task["workflow_run_id"]:
            close_workflow(task["workflow_run_id"])
    if event["to_state"] in ("needs_human", "failed", "expired") and task["state"] == event["to_state"]:
        observability.tell_trouble(task)
    elif event["to_state"] == "completed" and task["parent_task_id"] is None:
        observability.tell_done(task)


def _release_dependents(task: dict) -> None:
    """Queue, skip or cancel the tasks that waited for this one."""
    from .workflows import CONDITIONS

    for row in q("""SELECT a.* FROM task_dependencies d JOIN agent_tasks a ON a.task_id = d.task_id
                    WHERE d.depends_on_id = %s AND a.state = 'blocked'""", (task["task_id"],)):
        needs = q("""SELECT a.task_id, a.step_key, a.state, a.outcome FROM task_dependencies d
                     JOIN agent_tasks a ON a.task_id = d.depends_on_id WHERE d.task_id = %s""",
                  (row["task_id"],))
        if any(n["state"] not in lifecycle.TERMINAL for n in needs):
            continue
        skipped = [n for n in needs if n["state"] == "cancelled"]
        bad = [n for n in needs if n["state"] not in ("completed", "partially_completed")]
        name = row["condition"] or ""
        try:
            if name == "always":
                lifecycle.move(row["task_id"], "queued", reason="Earlier steps have finished.")
            elif bad and len(bad) == len(skipped):
                lifecycle.move(row["task_id"], "cancelled", reason="Not needed: an earlier step was "
                                                                   "skipped.")
            elif bad:
                lifecycle.move(row["task_id"], "cancelled",
                               reason="An earlier step did not finish: "
                                      + ", ".join(f"#{n['task_id']} {n['state']}" for n in bad))
            elif name and not CONDITIONS[name]({n["step_key"]: n["outcome"] or {} for n in needs}):
                lifecycle.move(row["task_id"], "cancelled", reason="Not needed for this case.")
            else:
                lifecycle.move(row["task_id"], "queued", reason="Earlier steps have finished.")
        except lifecycle.InvalidTransition:
            continue          # another worker released it first
    dispatch(task["org_id"])


def _wake_parent(parent_id: int) -> None:
    parent = one("SELECT * FROM agent_tasks WHERE task_id = %s", (parent_id,))
    if parent["state"] != "blocked" or any(
            c["state"] not in lifecycle.TERMINAL for c in children(parent_id)):
        return
    run = one("SELECT id FROM agent_runs WHERE task_id = %s AND status = 'waiting_children'",
              (parent_id,))
    if run:
        resume(run["id"])
        return
    try:
        lifecycle.move(parent_id, "queued", reason="All child tasks have finished.",
                       only_from={"blocked"})
    except lifecycle.InvalidTransition:
        return
    dispatch(parent["org_id"])


def close_workflow(workflow_run_id: int) -> None:
    """Copy the root task's state to the workflow run."""
    row = one("""SELECT w.*, a.state, a.outcome FROM agent_workflow_runs w
                 JOIN agent_tasks a ON a.task_id = w.root_task_id WHERE w.id = %s""",
              (workflow_run_id,))
    if row is None or row["state"] not in lifecycle.TERMINAL:
        return
    status = {"expired": "failed"}.get(row["state"], row["state"])
    q("""UPDATE agent_workflow_runs SET status = %s, finished_at = now(), summary = %s WHERE id = %s
         AND status IS DISTINCT FROM %s""",
      (status, str((row["outcome"] or {}).get("summary", ""))[:2000], workflow_run_id, status))


# ----------------------------------------------------------------------------- recovery

def backoff(attempt: int) -> timedelta:
    """30 s, 2 min, 8 min and so on up to an hour, each spread by up to a half."""
    return timedelta(seconds=min(3600, 30 * 4 ** (attempt - 1)) * random.uniform(1.0, 1.5))


def sweep() -> dict[str, int]:
    """Everything that time or a crash can leave undone. Runs on each tick of the job queue."""
    if not config.runtime_enabled():
        return {}
    from . import runtime, workflows

    counts = {"recovered": runtime.recover_leases()}
    _reconcile_board()
    for row in q("""SELECT * FROM agent_approvals WHERE status IN ('pending', 'approved')
                    AND expires_at <= now()"""):
        approvals.current(row["id"])
    for row in q("""SELECT r.id FROM agent_runs r WHERE r.status = 'waiting_approval'
                    AND NOT EXISTS (SELECT 1 FROM agent_approvals p WHERE p.run_id = r.id
                                    AND p.status = 'pending')"""):
        resume(row["id"])
    for row in q("SELECT task_id FROM agent_tasks WHERE state = 'retry_wait' AND retry_at <= now()"):
        _quietly(row["task_id"], "queued", "Trying again.", {"retry_wait"})
    for row in q("""SELECT task_id FROM agent_tasks WHERE deadline_at <= now() AND state IN
                    ('queued', 'retry_wait', 'blocked', 'awaiting_approval', 'needs_human')"""):
        with tx() as c:
            task_instances._stop_run(c, row["task_id"], "deadline", "timed_out")
            try:
                lifecycle.move(row["task_id"], "expired", reason="The deadline passed.", c=c)
            except lifecycle.InvalidTransition:
                pass
    counts["events"] = handle_events()
    # A parent whose last child finished while no worker was alive to react.
    for row in q("""SELECT p.task_id FROM agent_tasks p WHERE p.state = 'blocked'
                    AND EXISTS (SELECT 1 FROM agent_tasks k WHERE k.parent_task_id = p.task_id)
                    AND NOT EXISTS (SELECT 1 FROM agent_tasks k WHERE k.parent_task_id = p.task_id
                                    AND k.finished_at IS NULL)"""):
        _wake_parent(row["task_id"])
    for row in q("""SELECT DISTINCT d.depends_on_id AS id FROM agent_tasks a
                    JOIN task_dependencies d ON d.task_id = a.task_id
                    JOIN agent_tasks n ON n.task_id = d.depends_on_id
                    WHERE a.state = 'blocked' AND n.finished_at IS NOT NULL"""):
        _release_dependents(one("SELECT * FROM agent_tasks WHERE task_id = %s", (row["id"],)))
    if config.flag("AGENT_SCHEDULES_ENABLED"):
        counts["scheduled"] = workflows.start_due()
    if config.execution_enabled():
        with tx() as c:
            for row in tq(c, """SELECT r.id, r.org_id FROM agent_runs r WHERE r.status = 'queued'
                                AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.kind = %s
                                  AND j.status IN ('queued', 'running')
                                  AND (j.payload->>'run_id')::bigint = r.id)""", (JOB,)):
                _job(c, row["org_id"], row["id"])
        for row in q("SELECT DISTINCT org_id FROM agent_tasks WHERE state = 'queued'"):
            counts["started"] = counts.get("started", 0) + len(dispatch(row["org_id"]))
    return counts


def _quietly(task_id: int, to: str, reason: str, only_from: set[str]) -> None:
    try:
        lifecycle.move(task_id, to, reason=reason, only_from=only_from)
    except lifecycle.InvalidTransition:
        pass


def _reconcile_board() -> None:
    """A person who cancels the task on the shared board has cancelled the agent's work."""
    for row in q("""SELECT a.task_id, a.org_id, t.status FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                    WHERE a.finished_at IS NULL AND t.status IN ('cancelled', 'revoked', 'rejected')"""):
        try:
            task_instances.cancel(row["org_id"], row["task_id"], user=None,
                                  reason=f"The task was {row['status']} on the task board.")
        except (task_instances.TaskError, lifecycle.InvalidTransition):
            continue


@jobs.handler("agent_sweep")
def sweep_job(job: dict) -> dict:
    return sweep()


def validate_result(result: dict) -> None:
    from .tools.company import RESULT_SCHEMA

    schemas.validate(result, RESULT_SCHEMA)


ROUTER = definitions.ROUTER
