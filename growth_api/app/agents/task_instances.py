"""Creating agent-owned tasks and changing their owner.

Creation is one transaction: the task, its owner's instance, the assignment record and the first
state changes all exist, or none do. There is therefore no moment at which an agent task is visible
without an owner.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from ..auth import audit
from ..db import one, tone, tq, tx
from . import approvals, config, definitions, dispatcher, lifecycle, privacy

CATEGORY = "ai-company"
SYSTEM_EMAIL = "ai-company-os@system.invalid"


class TaskError(ValueError):
    pass


def system_user(c, org_id: int) -> int:
    """The creator of work that no person asked for. Cannot sign in, and is made only once the
    company has an owner, because first-run setup depends on there being no users at all."""
    if tone(c, "SELECT 1 FROM users WHERE role = 'owner' AND org_id = %s LIMIT 1", (org_id,)) is None:
        raise TaskError("Create the owner account before the AI Company OS starts work.")
    row = tone(c, """INSERT INTO users (email, name, role, active, org_id)
                     VALUES (%s, 'AI Company OS', 'viewer', false, %s)
                     ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email RETURNING id""",
               (SYSTEM_EMAIL if org_id == 1 else f"org{org_id}.{SYSTEM_EMAIL}", org_id))
    return row["id"]


def create(c, *, org_id: int, title: str, objective: str, agent_key: str = "", task_type: str = "",
           creator_id: int | None = None, source: str = "command",
           acceptance: list[str] | None = None, inputs: dict[str, Any] | None = None,
           risk: str = "low", data_class: str = "internal", tool_grants: list[str] | None = None,
           parent: dict | None = None, workflow_run_id: int | None = None, step_key: str | None = None,
           mode: str = "model", handler: str | None = None, condition: str | None = None,
           decision_flags: tuple[str, ...] = (),
           budget: Any = None, deadline_hours: float | None = None, dedupe_key: str | None = None,
           depends_on: list[int] | None = None, priority: str = "medium",
           hold: str = "") -> tuple[dict, bool]:
    """(task row, created). A repeated `dedupe_key` returns the task made the first time.

    `hold` keeps the task blocked with that reason, for a parent that waits for its children.
    """
    if dedupe_key:
        row = tone(c, "SELECT * FROM agent_tasks WHERE org_id = %s AND dedupe_key = %s",
                   (org_id, dedupe_key))
        if row:
            return row, False
    clean_title, clean_objective = (privacy.redact_text(x.strip())[0] for x in (title, objective))
    if not clean_title or not clean_objective:
        raise TaskError("A task needs a title and an objective.")
    choice = dispatcher.choose(org_id, text=f"{title} {objective}", task_type=task_type,
                               agent_key=agent_key)
    creator_id = creator_id or system_user(c, org_id)
    deadline = datetime.now(timezone.utc) + timedelta(hours=deadline_hours or 72)
    if budget is None:
        budget = config.money("AGENT_DEFAULT_RUN_BUDGET_USD") * 4
    task = tone(c, """INSERT INTO tasks (org_id, title, description, deliverables, priority, status,
                                         category, due_at, created_by, link_kind)
                      VALUES (%s,%s,%s,%s,%s,'draft',%s,%s,%s,'agent_task') RETURNING id""",
                (org_id, clean_title[:300], clean_objective[:4000], "\n".join(acceptance or []),
                 priority, CATEGORY, deadline, creator_id))
    task_id = task["id"]
    tq(c, "UPDATE tasks SET link_id = %s WHERE id = %s", (str(task_id), task_id))
    tq(c, """INSERT INTO task_status_history (org_id, task_id, from_status, to_status, actor_id, reason)
             VALUES (%s,%s,NULL,'draft',%s,'Created for the AI Company OS.')""",
       (org_id, task_id, creator_id))
    row = tone(c, """INSERT INTO agent_tasks (task_id, org_id, parent_task_id, root_task_id, depth,
                       workflow_run_id, step_key, task_type, execution_mode, handler, objective,
                       inputs, acceptance, tool_grants, risk, data_class, source, dedupe_key,
                       condition, budget_usd, deadline_at, decision_flags)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                     RETURNING *""",
               (task_id, org_id, parent["task_id"] if parent else None,
                (parent["root_task_id"] or parent["task_id"]) if parent else task_id,
                parent["depth"] + 1 if parent else 0, workflow_run_id, step_key, choice.task_type,
                mode, handler, clean_objective,
                json.dumps(privacy.redact(inputs or {})[0], default=str),
                json.dumps(acceptance or []),
                json.dumps(tool_grants) if tool_grants is not None else None, risk, data_class,
                source, dedupe_key, condition, budget, deadline, json.dumps(decision_flags)))
    lifecycle.event(c, org_id=org_id, task_id=task_id, kind="state", to_state="created",
                    actor=source, detail={"creator_id": creator_id})
    for other in depends_on or []:
        tq(c, """INSERT INTO task_dependencies (task_id, depends_on_id, created_by)
                 VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""", (task_id, other, creator_id))
    reason = choice.reason
    if step_key and choice.agent_key == agent_key:
        reason = f"Owns {'the workflow' if step_key == 'root' else 'this step of the plan'}."
    lifecycle.move(task_id, "classified", reason=f"Type {choice.task_type}.", c=c)
    _assign(c, row, choice.agent_key, reason, None)
    lifecycle.move(task_id, "assigned", reason=f"{choice.agent_key}: {reason}", c=c)
    if hold:
        row = lifecycle.move(task_id, "blocked", reason=hold, c=c)
    elif depends_on:
        row = lifecycle.move(task_id, "blocked", reason="Waiting for earlier steps.", c=c)
    else:
        row = lifecycle.move(task_id, "queued", c=c)
    return row, True


def _assign(c, task: dict, agent_key: str, reason: str, user_id: int | None) -> dict:
    definition = tone(c, """SELECT * FROM agent_definitions WHERE org_id = %s AND agent_key = %s""",
                      (task["org_id"], agent_key))
    if definition is None:
        raise TaskError(f"The agent {agent_key} is not set up. Start the app once to add it.")
    old = tone(c, """UPDATE agent_instances SET is_current = false, status = 'superseded',
                            ended_at = now() WHERE task_id = %s AND is_current RETURNING id""",
               (task["task_id"],))
    new = tone(c, """INSERT INTO agent_instances (org_id, task_id, definition_id, definition_version,
                                                  agent_key, assignment_reason, assigned_by)
                     VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
               (task["org_id"], task["task_id"], definition["id"], definition["version"], agent_key,
                reason[:500], user_id))
    tq(c, """INSERT INTO agent_assignments (org_id, task_id, from_instance_id, to_instance_id, reason,
                                            actor_id) VALUES (%s,%s,%s,%s,%s,%s)""",
       (task["org_id"], task["task_id"], old["id"] if old else None, new["id"], reason[:500], user_id))
    return new


def _stop_run(c, task_id: int, why: str, status: str = "cancelled") -> None:
    tq(c, """UPDATE agent_runs SET status = %s, error_code = %s, finished_at = now(), checkpoint = NULL,
                    lease_owner = NULL, lease_until = NULL
             WHERE task_id = %s AND status IN ('queued','running','waiting_approval',
                                               'waiting_children')""", (status, why, task_id))
    approvals.withdraw(c, task_id)


def reassign(org_id: int, task_id: int, agent_key: str, *, user: dict, reason: str) -> dict:
    """Give the task to another agent. The old instance and its runs stay as history."""
    if not reason.strip():
        raise TaskError("Say why the task is changing owner.")
    definition = one("""SELECT status FROM agent_definitions WHERE org_id = %s AND agent_key = %s""",
                     (org_id, agent_key))
    if definition is None or definition["status"] != "active":
        raise TaskError("Choose an active agent.")
    with tx() as c:
        task = _locked(c, org_id, task_id)
        if task["state"] in ("completed", "cancelled"):
            raise TaskError(f"The task is already {task['state']}.")
        if task["execution_mode"] != "model":
            raise TaskError("This step is run by code, so its owner is fixed.")
        current = tone(c, "SELECT agent_key FROM agent_instances WHERE task_id = %s AND is_current",
                       (task_id,))
        if current and current["agent_key"] == agent_key:
            raise TaskError("That agent already owns the task.")
        _stop_run(c, task_id, "reassigned")
        new = _assign(c, task, agent_key, reason.strip(), user["id"])
        lifecycle.event(c, org_id=org_id, task_id=task_id, kind="reassigned", actor_kind="user",
                        actor=str(user["id"]), detail={"to": agent_key, "reason": reason})
        _requeue(c, task, f"Reassigned to {agent_key}.", user)
    audit("agent_task_reassigned", f"task #{task_id}", f"{agent_key}: {reason}", user=user)
    return new


def _locked(c, org_id: int, task_id: int) -> dict:
    task = tone(c, "SELECT * FROM agent_tasks WHERE task_id = %s AND org_id = %s FOR UPDATE",
                (task_id, org_id))
    if task is None:
        raise lifecycle.NotFound(f"agent task {task_id}")
    return task


def _requeue(c, task: dict, reason: str, user: dict | None) -> None:
    """Back to `queued` from wherever it is, through allowed transitions only."""
    actor = {"actor_kind": "user", "actor": str(user["id"])} if user else {}
    state = task["state"]
    if state == "queued":
        return
    if "queued" not in lifecycle.ALLOWED[state]:
        lifecycle.move(task["task_id"], "needs_human", reason=reason, c=c, **actor)
    lifecycle.move(task["task_id"], "queued", reason=reason, c=c, **actor)


def retry(org_id: int, task_id: int, *, user: dict, note: str = "") -> dict:
    """Start another attempt. A note becomes an input the agent reads; the attempt is a new run
    linked to the one before it."""
    with tx() as c:
        task = _locked(c, org_id, task_id)
        if "queued" not in lifecycle.ALLOWED[task["state"]] or task["state"] in ("assigned",
                                                                                 "blocked"):
            raise TaskError(f"A task that is {task['state'].replace('_', ' ')} cannot be retried.")
        if one("""SELECT 1 FROM agent_tool_calls WHERE task_id = %s AND status = 'unknown'
                  AND mutates""", (task_id,)) and not note.strip():
            raise TaskError("An outside action may have happened. Check it, then retry with a note "
                            "saying what you found.")
        if note.strip():
            answers = [*task["inputs"].get("notes_from_people", []),
                       {"from": user["name"], "at": datetime.now(timezone.utc).isoformat(),
                        "text": privacy.redact_text(note.strip())[0][:3000]}]
            tq(c, """UPDATE agent_tasks SET inputs = inputs || %s WHERE task_id = %s""",
               (json.dumps({"notes_from_people": answers}), task_id))
            # The person has looked at these, so their idempotency keys no longer block the action.
            tq(c, """UPDATE agent_tool_calls SET status = 'error', error_code = 'reconciled'
                     WHERE task_id = %s AND status = 'unknown'""", (task_id,))
        tq(c, """UPDATE agent_tasks SET retry_at = NULL,
                        deadline_at = GREATEST(deadline_at, now() + interval '24 hours'),
                        budget_usd = CASE WHEN budget_usd > 0 AND spent_usd >= budget_usd
                                          THEN spent_usd + %s ELSE budget_usd END
                 WHERE task_id = %s""", (config.money("AGENT_DEFAULT_RUN_BUDGET_USD"), task_id))
        lifecycle.move(task_id, "queued", reason="Retried by a person.", actor_kind="user",
                       actor=str(user["id"]), c=c)
    audit("agent_task_retried", f"task #{task_id}", note, user=user)
    return lifecycle.get(task_id, org_id)


def cancel(org_id: int, task_id: int, *, user: dict | None, reason: str) -> list[int]:
    """Cancel a task and everything below it that has not finished."""
    done: list[int] = []
    with tx() as c:
        _locked(c, org_id, task_id)
        rows = tq(c, """WITH RECURSIVE down AS (
                          SELECT task_id FROM agent_tasks WHERE task_id = %s
                          UNION SELECT a.task_id FROM agent_tasks a
                                JOIN down ON a.parent_task_id = down.task_id)
                        SELECT a.task_id, a.state FROM agent_tasks a JOIN down USING (task_id)
                        ORDER BY a.task_id DESC FOR UPDATE OF a""", (task_id,))
        for row in rows:
            if "cancelled" not in lifecycle.ALLOWED[row["state"]]:
                continue
            _stop_run(c, row["task_id"], "cancelled")
            lifecycle.move(row["task_id"], "cancelled", reason=reason, c=c,
                           actor_kind="user" if user else "system",
                           actor=str(user["id"]) if user else "")
            done.append(row["task_id"])
    if not done:
        raise TaskError("The task has already finished.")
    if user:
        audit("agent_task_cancelled", f"task #{task_id}", reason, user=user)
    return done


def resolve(org_id: int, task_id: int, *, user: dict, note: str) -> dict:
    """A person finished or checked the work themselves and records the result. This is the only way
    to complete a task without the checker, and it names the person who vouches for it."""
    if len(note.strip()) < 10:
        raise TaskError("Describe the result and how you checked it.")
    with tx() as c:
        task = _locked(c, org_id, task_id)
        if task["state"] != "needs_human":
            raise TaskError("Only a task waiting for a person can be resolved this way.")
        text = privacy.redact_text(note.strip())[0][:4000]
        lifecycle.move(task_id, "verifying", reason="Resolved by a person.", c=c, actor_kind="user",
                       actor=str(user["id"]))
        tq(c, """UPDATE agent_tasks SET verification = %s, outcome = COALESCE(outcome, '{}'::jsonb) || %s
                 WHERE task_id = %s""",
           (json.dumps({"verdict": "pass", "evaluator": "human", "by": user["name"], "note": text}),
            json.dumps({"summary": text, "status": "completed", "resolved_by": user["name"]}), task_id))
        agent = tone(c, "SELECT agent_key FROM agent_instances WHERE task_id = %s AND is_current",
                     (task_id,))["agent_key"]
        tq(c, """INSERT INTO agent_evaluations (org_id, task_id, agent_key, evaluator, verdict, note,
                                                created_by) VALUES (%s,%s,%s,'human','pass',%s,%s)""",
           (org_id, task_id, agent, text, user["id"]))
        lifecycle.move(task_id, "completed", reason=f"Confirmed by {user['name']}.", c=c,
                       actor_kind="user", actor=str(user["id"]))
    audit("agent_task_resolved", f"task #{task_id}", note, user=user)
    return lifecycle.get(task_id, org_id)


def default_acceptance(agent_key: str) -> list[str]:
    agent = definitions.BY_KEY.get(agent_key)
    return list(agent.success) if agent else ["The request is answered with evidence."]
