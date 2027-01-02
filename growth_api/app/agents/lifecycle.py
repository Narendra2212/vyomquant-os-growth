"""The task state machine. Every change of `agent_tasks.state` in the system goes through `move`.

One transaction writes the state, its audit event and the matching `tasks.status`, so the human
task board is always a projection of the agent lifecycle and never a second opinion about it.
"""
from __future__ import annotations

import json

from ..db import one, tone, tq, tx

TERMINAL = frozenset({"completed", "partially_completed", "failed", "cancelled", "expired"})
#: `completed` is reachable only from `verifying`. That is the rule the whole design rests on.
ALLOWED: dict[str, frozenset[str]] = {
    "created": frozenset({"classified", "cancelled"}),
    "classified": frozenset({"assigned", "cancelled"}),
    "assigned": frozenset({"queued", "blocked", "cancelled", "needs_human"}),
    "queued": frozenset({"planning", "blocked", "cancelled", "expired", "needs_human", "failed"}),
    "planning": frozenset({"executing", "retry_wait", "failed", "cancelled", "expired", "blocked",
                           "needs_human"}),
    "executing": frozenset({"verifying", "awaiting_approval", "blocked", "retry_wait", "failed",
                            "cancelled", "expired", "needs_human"}),
    "verifying": frozenset({"completed", "partially_completed", "executing", "retry_wait", "failed",
                            "cancelled", "needs_human"}),
    "awaiting_approval": frozenset({"executing", "blocked", "cancelled", "expired", "needs_human",
                                    "failed"}),
    "blocked": frozenset({"queued", "executing", "cancelled", "expired", "failed", "needs_human"}),
    "retry_wait": frozenset({"queued", "cancelled", "expired", "failed", "needs_human"}),
    "needs_human": frozenset({"queued", "verifying", "cancelled", "failed", "expired"}),
    "failed": frozenset({"queued"}),          # an explicit retry
    "expired": frozenset({"queued"}),
    "partially_completed": frozenset({"queued"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
}
#: agent state -> status on the shared task board.
PROJECTION = {
    "created": "draft", "classified": "draft", "assigned": "accepted", "queued": "accepted",
    "planning": "in_progress", "executing": "in_progress", "verifying": "in_progress",
    "awaiting_approval": "on_hold", "retry_wait": "on_hold", "blocked": "blocked",
    "needs_human": "blocked", "completed": "approved", "partially_completed": "submitted_for_review",
    "failed": "rejected", "expired": "cancelled", "cancelled": "cancelled",
}
PROGRESS = {"completed": 100, "verifying": 90, "executing": 50, "planning": 20}
#: States whose arrival somebody has to react to: a parent, a dependent, or the owner.
SIGNALS = TERMINAL | {"needs_human", "awaiting_approval"}


class InvalidTransition(ValueError):
    pass


class NotFound(LookupError):
    pass


def event(c, *, org_id: int, kind: str, task_id: int | None = None, run_id: int | None = None,
          from_state: str | None = None, to_state: str | None = None, actor_kind: str = "system",
          actor: str = "", detail: dict | None = None, needs_handling: bool = False) -> None:
    from .privacy import redact

    tq(c, """INSERT INTO agent_events (org_id, task_id, run_id, kind, from_state, to_state,
                                       actor_kind, actor, detail, needs_handling)
             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
       (org_id, task_id, run_id, kind, from_state, to_state, actor_kind, actor[:120],
        json.dumps(redact(detail or {})[0], default=str), needs_handling))


def move(task_id: int, to: str, *, reason: str = "", actor_kind: str = "system", actor: str = "",
         run_id: int | None = None, c=None, detail: dict | None = None,
         only_from: frozenset[str] | set[str] | None = None) -> dict:
    """Change state or raise. The row is locked, so two workers cannot both win a transition."""
    if c is None:
        with tx() as own:
            return move(task_id, to, reason=reason, actor_kind=actor_kind, actor=actor,
                        run_id=run_id, c=own, detail=detail, only_from=only_from)
    row = tone(c, "SELECT * FROM agent_tasks WHERE task_id = %s FOR UPDATE", (task_id,))
    if row is None:
        raise NotFound(f"agent task {task_id}")
    current = row["state"]
    if to not in ALLOWED[current] or (only_from is not None and current not in only_from):
        raise InvalidTransition(f"{current} cannot become {to}")
    if to == "completed" and not (row["verification"] or {}).get("verdict") == "pass":
        raise InvalidTransition("a task cannot complete without a passing verification")
    done = to in TERMINAL
    row = tone(c, """UPDATE agent_tasks SET state = %s, state_reason = %s, updated_at = now(),
                            finished_at = CASE WHEN %s THEN now() ELSE NULL END
                     WHERE task_id = %s RETURNING *""", (to, reason[:500], done, task_id))
    status = PROJECTION[to]
    before = tone(c, "SELECT status FROM tasks WHERE id = %s", (task_id,))["status"]
    tq(c, """UPDATE tasks SET status = %s, updated_at = now(),
                    progress_pct = COALESCE(%s, progress_pct),
                    closed_at = CASE WHEN %s THEN now() ELSE NULL END
             WHERE id = %s""", (status, PROGRESS.get(to), done, task_id))
    if before != status:
        tq(c, """INSERT INTO task_status_history (org_id, task_id, from_status, to_status, actor_id,
                                                  reason)
                 VALUES (%s,%s,%s,%s,NULL,%s)""",
           (row["org_id"], task_id, before, status,
            f"AI Company OS: {to.replace('_', ' ')}. {reason}"[:500].strip()))
    if to == "queued":
        tq(c, """UPDATE agent_instances SET status = 'active', ended_at = NULL
                 WHERE task_id = %s AND is_current""", (task_id,))
    if done:
        tq(c, """UPDATE agent_instances SET status = 'finished', ended_at = now()
                 WHERE task_id = %s AND is_current""", (task_id,))
    event(c, org_id=row["org_id"], task_id=task_id, run_id=run_id, kind="state", from_state=current,
          to_state=to, actor_kind=actor_kind, actor=actor, detail={"reason": reason, **(detail or {})},
          needs_handling=to in SIGNALS)
    return row


def get(task_id: int, org_id: int | None = None) -> dict:
    row = one("""SELECT a.*, t.title, t.priority, t.description, t.created_by FROM agent_tasks a
                 JOIN tasks t ON t.id = a.task_id
                 WHERE a.task_id = %s AND (%s::bigint IS NULL OR a.org_id = %s)""",
              (task_id, org_id, org_id))
    if row is None:
        raise NotFound(f"agent task {task_id}")
    return row
