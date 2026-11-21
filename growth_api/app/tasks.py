"""Task management: assignment, acceptance, progress, review and the deadline sweep.

The module is organised so that the rules are separable from the plumbing. `TRANSITIONS` and
`check_transition` are pure functions over a task row and a user row, and they are where every
question about who may do what is answered. The routes below call them; they never re-derive the
answer, so there is exactly one place a permission rule lives.

Three decisions are worth stating before the code, because each one looks like an omission
against the requirement list.

**There is no `overdue` status.** Overdue is `due_at < now()` over a non-terminal status: a
predicate that is true the moment the deadline passes, with no job having run. A stored status
needs a writer, and a writer that stamps `overdue` over `submitted_for_review` destroys the
state an administrator needs in order to act. `is_overdue` and `overdue_clause` are the two
forms of the same predicate, one for Python and one for SQL.

**`assigned` and `awaiting_acceptance` are one status.** Assignment is what creates the wait. Two
statuses with one meaning drift apart, and the first thing to drift would be which of them the
notification fires on.

**"Request clarification" is not a status.** The assignee still holds the task and is still
working; nothing has changed hands or stalled. It is a `task_updates` row of kind
`clarification` that notifies the creator and managers, which is what the requirement actually
asks for -- a question with an answer in the timeline.

Nothing deletes from `task_updates`, `task_status_history` or `task_attachments`, and no task row
is ever deleted. Revocation and rejection are transitions, so a revoked task keeps every note,
every attachment and the full transition record. That is the requirement's "do not erase task or
approval history", implemented as an absence of delete statements rather than as a policy.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Request, UploadFile)
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from . import jobs, notify, storage
from .auth import ROLE_RANK, audit, current_user
from .common import require_key, require_viewer
from .db import one, q, tone, tq, tx
from .orgs import require_org
from .ui import admin_page, esc

router = APIRouter(tags=["tasks"])
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")

#: The rank at which a user may act on a task they are not assigned to: create, assign, approve,
#: revoke, reschedule. Below it, a user can only act on their own assignments.
MANAGER_ROLE = "manager"

PRIORITIES: tuple[str, ...] = ("low", "medium", "high", "critical")
PRIORITY_LABEL = {"low": "Low", "medium": "Medium", "high": "High", "critical": "Critical"}
PRIORITY_RANK = {p: i for i, p in enumerate(PRIORITIES)}

STATUSES: tuple[str, ...] = (
    "draft", "awaiting_acceptance", "accepted", "in_progress", "on_hold", "blocked",
    "submitted_for_review", "changes_requested", "approved", "rejected", "revoked", "cancelled",
)

STATUS_LABEL = {
    "draft": "Draft",
    "awaiting_acceptance": "Awaiting acceptance",
    "accepted": "Accepted",
    "in_progress": "In progress",
    "on_hold": "On hold",
    "blocked": "Blocked",
    "submitted_for_review": "Submitted for review",
    "changes_requested": "Changes requested",
    "approved": "Approved",
    "rejected": "Rejected",
    "revoked": "Revoked",
    "cancelled": "Cancelled",
}

#: A status from which nothing further happens. Used by the deadline sweep (a closed task cannot
#: become overdue) and by the dashboards.
TERMINAL: frozenset[str] = frozenset({"approved", "rejected", "revoked", "cancelled"})

#: Statuses where the assignee is expected to be working. A task here with a passed deadline is
#: the overdue set. `draft` is excluded because it has not been assigned to anybody yet, so
#: there is nobody to warn.
ACTIVE: frozenset[str] = frozenset({
    "awaiting_acceptance", "accepted", "in_progress", "on_hold", "blocked",
    "submitted_for_review", "changes_requested"})

#: Who may perform a transition.
#:   "assignee" -- a live assignee of this task (holder or collaborator)
#:   "manager"  -- rank >= MANAGER_ROLE, any task in the organisation
ACTOR_ASSIGNEE = "assignee"
ACTOR_MANAGER = "manager"


@dataclass(frozen=True, slots=True)
class Transition:
    """One legal status change: who may make it, what it is called, and what it requires."""

    to: str
    actor: str
    label: str
    #: A transition that records a reason the other party will read. Enforced, not advisory:
    #: `check_transition` refuses without one. A rejection with no reason is the thing the
    #: requirement's "the user must provide a reason" exists to prevent.
    requires_reason: bool = False
    #: Refuse when the actor is the person whose submission is under review. Review exists to be
    #: a second pair of eyes, and a manager who did the work and approved it has had none. The
    #: platform owner is exempt: the brief grants the owner recovery authority, and a one-person
    #: organisation would otherwise have no way to close a task at all.
    forbids_self_review: bool = False


def _t(to, actor, label, **kw) -> Transition:
    return Transition(to=to, actor=actor, label=label, **kw)


#: The state machine. Keyed from-status, then to-status. A pair absent from this table is not a
#: legal transition, which is what makes "is this allowed" a lookup rather than a chain of ifs
#: spread across the route handlers.
TRANSITIONS: dict[str, dict[str, Transition]] = {
    "draft": {
        "awaiting_acceptance": _t("awaiting_acceptance", ACTOR_MANAGER, "Assign"),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "awaiting_acceptance": {
        "accepted": _t("accepted", ACTOR_ASSIGNEE, "Accept"),
        "rejected": _t("rejected", ACTOR_ASSIGNEE, "Decline", requires_reason=True),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "accepted": {
        "in_progress": _t("in_progress", ACTOR_ASSIGNEE, "Start work"),
        "on_hold": _t("on_hold", ACTOR_ASSIGNEE, "Put on hold", requires_reason=True),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "in_progress": {
        "submitted_for_review": _t("submitted_for_review", ACTOR_ASSIGNEE, "Submit for review"),
        "on_hold": _t("on_hold", ACTOR_ASSIGNEE, "Put on hold", requires_reason=True),
        "blocked": _t("blocked", ACTOR_ASSIGNEE, "Report blocker", requires_reason=True),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "on_hold": {
        "in_progress": _t("in_progress", ACTOR_ASSIGNEE, "Resume"),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "blocked": {
        "in_progress": _t("in_progress", ACTOR_ASSIGNEE, "Unblocked, resume"),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "submitted_for_review": {
        "approved": _t("approved", ACTOR_MANAGER, "Approve", forbids_self_review=True),
        "changes_requested": _t("changes_requested", ACTOR_MANAGER, "Request changes",
                                requires_reason=True, forbids_self_review=True),
        "rejected": _t("rejected", ACTOR_MANAGER, "Reject", requires_reason=True,
                       forbids_self_review=True),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "changes_requested": {
        "in_progress": _t("in_progress", ACTOR_ASSIGNEE, "Resume work"),
        "revoked": _t("revoked", ACTOR_MANAGER, "Revoke", requires_reason=True),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    # A rejected or revoked task is reassignable: the work still needs doing and the history of
    # the first attempt is worth keeping on the same task rather than starting a fresh one.
    "rejected": {
        "awaiting_acceptance": _t("awaiting_acceptance", ACTOR_MANAGER, "Reassign"),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    "revoked": {
        "awaiting_acceptance": _t("awaiting_acceptance", ACTOR_MANAGER, "Reassign"),
        "cancelled": _t("cancelled", ACTOR_MANAGER, "Cancel"),
    },
    # Approved and cancelled are final. Reopening an approved task would make "approved" mean
    # "approved for now", and the audit question "was this signed off" would stop having an
    # answer.
    "approved": {},
    "cancelled": {},
}


# ---------------- pure predicates ----------------

def is_manager(user) -> bool:
    return bool(user) and ROLE_RANK.get(user["role"], 0) >= ROLE_RANK[MANAGER_ROLE]


def is_overdue(task, now: datetime | None = None) -> bool:
    """The derived overdue flag. See the module docstring for why it is not a status."""
    if task.get("due_at") is None or task["status"] not in ACTIVE:
        return False
    return task["due_at"] < (now or datetime.now(timezone.utc))


#: The SQL form of `is_overdue`. The same rule in two languages is a real risk, so the two are
#: declared next to each other and a test asserts they agree on the same rows. The `%s` is the
#: ACTIVE list, passed by every caller.
OVERDUE_SQL = "t.due_at IS NOT NULL AND t.due_at < now() AND t.status = ANY(%s)"


def check_transition(task, to_status: str, user, reason: str = "",
                     assignee_ids: set[int] | None = None) -> tuple[bool, str]:
    """Whether `user` may move `task` to `to_status`, and why not when they may not.

    Returns a reason rather than raising so the caller decides the response shape: a route
    raises 403, the UI uses it to decide which buttons to render, and a test asserts on the
    text. The message is written for the person who tried, so it says what would make it work.
    """
    if not user:
        return False, "Sign in required."
    if task["org_id"] != user.get("org_id"):
        # Not "forbidden": a task in another organisation does not exist as far as this user is
        # concerned, and saying otherwise confirms an id they should not be able to probe.
        return False, "No such task."
    legal = TRANSITIONS.get(task["status"], {})
    move = legal.get(to_status)
    if move is None:
        options = ", ".join(STATUS_LABEL[s] for s in legal) or "nothing"
        return False, (f"A task that is {STATUS_LABEL[task['status']].lower()} cannot become "
                       f"{STATUS_LABEL.get(to_status, to_status).lower()}. Available: {options}.")

    if move.actor == ACTOR_MANAGER and not is_manager(user):
        return False, (f"Your role ({user['role']}) cannot {move.label.lower()} a task. "
                       f"Ask a manager or an administrator.")
    if move.actor == ACTOR_ASSIGNEE:
        ids = assignee_ids if assignee_ids is not None else live_assignee_ids(task["id"])
        if user["id"] not in ids:
            return False, (f"Only someone this task is assigned to can {move.label.lower()}. "
                           f"A manager can reassign it.")
    if move.requires_reason and not reason.strip():
        return False, f"{move.label} needs a reason. The other person will read it."
    if move.forbids_self_review and user["role"] != "owner":
        ids = assignee_ids if assignee_ids is not None else live_assignee_ids(task["id"])
        if user["id"] in ids:
            return False, ("You submitted this work, so you cannot review it. Ask another "
                           "manager, administrator or the owner.")
    return True, ""


def available_transitions(task, user, assignee_ids: set[int] | None = None) -> list[Transition]:
    """The transitions `user` may actually perform on `task`, for rendering controls.

    Derived from `check_transition` rather than from a parallel rule set, so a button cannot
    appear for an action the handler will refuse. `requires_reason` transitions are included --
    the form collects the reason, and the handler re-checks it.
    """
    ids = assignee_ids if assignee_ids is not None else live_assignee_ids(task["id"])
    out = []
    for move in TRANSITIONS.get(task["status"], {}).values():
        ok, _ = check_transition(task, move.to, user,
                                 reason="x" if move.requires_reason else "",
                                 assignee_ids=ids)
        if ok:
            out.append(move)
    return out


# ---------------- reads ----------------

def live_assignee_ids(task_id: int) -> set[int]:
    """Assignees who still hold the task. `removed_at` rows are history, not assignment."""
    return {r["user_id"] for r in q(
        "SELECT user_id FROM task_assignees WHERE task_id = %s AND removed_at IS NULL",
        (task_id,))}


def get_task(task_id: int, org_id: int):
    """One task, scoped to an organisation. None when it does not exist *for this tenant*.

    The organisation is in the WHERE clause rather than checked after the fetch. A check
    afterwards is a rule someone can forget at the next call site; a predicate cannot be
    forgotten because without it the query returns nothing useful.
    """
    return one("SELECT * FROM tasks WHERE id = %s AND org_id = %s", (task_id, org_id))


def task_assignees(task_id: int) -> list[dict]:
    return q("""SELECT a.*, u.name, u.email, u.role
                  FROM task_assignees a JOIN users u ON u.id = a.user_id
                 WHERE a.task_id = %s
                 ORDER BY a.removed_at NULLS FIRST, a.role, u.name""", (task_id,))


def task_timeline(task_id: int) -> list[dict]:
    """The activity timeline: updates with their attachments, oldest first.

    Attachments are aggregated in the query rather than fetched per update, because a task with
    forty updates would otherwise cost forty round trips -- `db.q` opens a connection per
    statement, so an N+1 here is forty connections.
    """
    return q(f"""SELECT u.id, u.kind, u.body, u.progress_pct, u.from_status, u.to_status,
                        to_char(u.created_at AT TIME ZONE '{TZ}', 'DD Mon YYYY HH24:MI') AS at,
                        coalesce(au.name, 'system') AS who, au.email AS who_email,
                        coalesce(
                          (SELECT json_agg(json_build_object('id', f.id, 'filename', f.filename,
                                                             'bytes', f.bytes, 'mime', f.mime)
                                           ORDER BY f.id)
                             FROM task_attachments f WHERE f.update_id = u.id), '[]'::json
                        ) AS files
                   FROM task_updates u LEFT JOIN users au ON au.id = u.user_id
                  WHERE u.task_id = %s
                  ORDER BY u.created_at, u.id""", (task_id,))


def status_history(task_id: int) -> list[dict]:
    return q(f"""SELECT h.from_status, h.to_status, h.reason,
                        to_char(h.at AT TIME ZONE '{TZ}', 'DD Mon YYYY HH24:MI') AS at,
                        coalesce(u.name, 'system') AS who
                   FROM task_status_history h LEFT JOIN users u ON u.id = h.actor_id
                  WHERE h.task_id = %s ORDER BY h.at, h.id""", (task_id,))


def dependencies(task_id: int) -> dict[str, list[dict]]:
    """What this task waits on, and what waits on it.

    Both directions, because the blocking question has two useful forms: "can I start" needs the
    first, and "who do I unblock by finishing" needs the second.
    """
    return {
        "blocked_by": q("""SELECT t.id, t.title, t.status FROM task_dependencies d
                             JOIN tasks t ON t.id = d.depends_on_id
                            WHERE d.task_id = %s ORDER BY t.id""", (task_id,)),
        "blocks": q("""SELECT t.id, t.title, t.status FROM task_dependencies d
                         JOIN tasks t ON t.id = d.task_id
                        WHERE d.depends_on_id = %s ORDER BY t.id""", (task_id,)),
    }


def unmet_dependencies(task_id: int) -> list[dict]:
    """Dependencies that are not yet approved. The reason a task cannot start.

    'approved' and not merely 'not active': a dependency that was cancelled or revoked is not
    satisfied either, and treating it as satisfied would let work start on a foundation that was
    abandoned.
    """
    return q("""SELECT t.id, t.title, t.status FROM task_dependencies d
                  JOIN tasks t ON t.id = d.depends_on_id
                 WHERE d.task_id = %s AND t.status <> 'approved' ORDER BY t.id""", (task_id,))


def list_tasks(org_id: int, *, assignee_id: int | None = None, status: str = "",
               priority: str = "", category: str = "", search: str = "",
               overdue_only: bool = False, open_only: bool = False,
               sort: str = "due", limit: int = 50, offset: int = 0) -> list[dict]:
    """The one query behind every dashboard, with filtering, search, sorting and pagination.

    Every filter is a parameterised predicate. `sort` is the only part that reaches the SQL text
    and it is resolved through `_SORTS`, a closed map, so an unrecognised value falls back to
    the default instead of being interpolated -- an ORDER BY cannot be parameterised, which makes
    a whitelist the only safe way to vary it.
    """
    # psycopg binds `%s` positionally in the order they appear in the SQL *text*, and the
    # overdue expression in the SELECT list carries one. So the parameter list is assembled in
    # three segments -- select, where, paging -- rather than appended to as the clauses are
    # built. Getting this wrong does not raise a binding error; it silently hands `org_id` to
    # `status = ANY(...)`, which is how this was found.
    select_params: list = [sorted(ACTIVE)]
    where = ["t.org_id = %s"]
    params: list = [org_id]
    if assignee_id is not None:
        # EXISTS rather than a JOIN: a task with two assignees would otherwise appear twice in
        # one person's list, and DISTINCT would then fight the ORDER BY.
        where.append("EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id = t.id "
                     "AND a.user_id = %s AND a.removed_at IS NULL)")
        params.append(assignee_id)
    if status in STATUSES:
        where.append("t.status = %s")
        params.append(status)
    if priority in PRIORITIES:
        where.append("t.priority = %s")
        params.append(priority)
    if category:
        where.append("t.category = %s")
        params.append(category)
    if search.strip():
        # ESCAPE '\' and an escaped needle, so a `%` or `_` typed into the search box is
        # searched for rather than interpreted. Not a safety problem -- the needle is a bound
        # parameter either way -- but a plain `%` otherwise matches every task, which is a
        # confusing answer to a reasonable query.
        where.append(r"(t.title ILIKE %s ESCAPE '\' OR t.description ILIKE %s ESCAPE '\')")
        needle = f"%{_like_escape(search.strip()[:100])}%"
        params += [needle, needle]
    if open_only:
        where.append("NOT (t.status = ANY(%s))")
        params.append(sorted(TERMINAL))
    if overdue_only:
        where.append("(" + OVERDUE_SQL + ")")
        params.append(sorted(ACTIVE))

    paging = [max(1, min(int(limit), 200)), max(0, int(offset))]
    return q(f"""
        SELECT t.*, {_PRIORITY_ORDER} AS priority_order,
               ({OVERDUE_SQL}) AS overdue,
               to_char(t.due_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') AS due_label,
               (SELECT string_agg(u.name, ', ' ORDER BY u.name)
                  FROM task_assignees a JOIN users u ON u.id = a.user_id
                 WHERE a.task_id = t.id AND a.removed_at IS NULL) AS assignee_names
          FROM tasks t
         WHERE {' AND '.join(where)}
         ORDER BY {_SORTS.get(sort, _SORTS['due'])}
         LIMIT %s OFFSET %s""", tuple(select_params + params + paging))


#: CASE expression ranking priority for ORDER BY. Alphabetical order puts 'critical' before
#: 'low' by luck and 'high' before 'medium' wrongly, so the rank is explicit.
_PRIORITY_ORDER = ("CASE t.priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                   "WHEN 'medium' THEN 2 ELSE 3 END")

#: Closed set of sort orders. An ORDER BY clause cannot be a bound parameter, so this map is what
#: stands between a query-string value and the SQL text.
_SORTS: dict[str, str] = {
    "due": "t.due_at NULLS LAST, " + _PRIORITY_ORDER + ", t.id DESC",
    "priority": _PRIORITY_ORDER + ", t.due_at NULLS LAST, t.id DESC",
    "created": "t.created_at DESC, t.id DESC",
    "status": "t.status, t.due_at NULLS LAST, t.id DESC",
    "progress": "t.progress_pct DESC, t.due_at NULLS LAST, t.id DESC",
}


def _like_escape(text: str) -> str:
    """Escape the three characters LIKE treats as syntax, for a literal substring search.

    The backslash goes first: escaping it after the others would double the backslashes this
    function just added.
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def workload(org_id: int) -> list[dict]:
    """Open tasks per person, for the administration dashboard's workload view.

    A LEFT JOIN from users so somebody with nothing assigned appears with a zero rather than
    vanishing -- an even distribution and an idle team look identical otherwise.
    """
    return q("""SELECT u.id, u.name, u.role,
                       count(t.id) FILTER (WHERE NOT (t.status = ANY(%s))) AS open_tasks,
                       count(t.id) FILTER (WHERE t.due_at IS NOT NULL AND t.due_at < now()
                                             AND t.status = ANY(%s)) AS overdue_tasks,
                       count(t.id) FILTER (WHERE t.status = 'submitted_for_review') AS in_review
                  FROM users u
                  LEFT JOIN task_assignees a ON a.user_id = u.id AND a.removed_at IS NULL
                  LEFT JOIN tasks t ON t.id = a.task_id AND t.org_id = u.org_id
                 WHERE u.org_id = %s AND u.active
                 GROUP BY u.id, u.name, u.role
                 ORDER BY open_tasks DESC, u.name""",
             (sorted(TERMINAL), sorted(ACTIVE), org_id))


def summary(org_id: int, user_id: int) -> dict:
    """The counts both dashboards head with, in one query rather than six."""
    return one("""SELECT
        (SELECT count(*) FROM tasks t WHERE t.org_id = %(org)s
           AND NOT (t.status = ANY(%(terminal)s))) AS open_total,
        (SELECT count(*) FROM tasks t WHERE t.org_id = %(org)s
           AND t.status = 'submitted_for_review') AS in_review,
        (SELECT count(*) FROM tasks t WHERE t.org_id = %(org)s AND t.due_at IS NOT NULL
           AND t.due_at < now() AND t.status = ANY(%(active)s)) AS overdue,
        (SELECT count(*) FROM tasks t WHERE t.org_id = %(org)s AND t.priority = 'critical'
           AND NOT (t.status = ANY(%(terminal)s))) AS critical,
        (SELECT count(*) FROM tasks t JOIN task_assignees a ON a.task_id = t.id
           WHERE t.org_id = %(org)s AND a.user_id = %(me)s AND a.removed_at IS NULL
             AND NOT (t.status = ANY(%(terminal)s))) AS mine_open,
        (SELECT count(*) FROM tasks t JOIN task_assignees a ON a.task_id = t.id
           WHERE t.org_id = %(org)s AND a.user_id = %(me)s AND a.removed_at IS NULL
             AND t.status = 'awaiting_acceptance') AS mine_awaiting
    """, {"org": org_id, "me": user_id, "terminal": sorted(TERMINAL), "active": sorted(ACTIVE)})


# ---------------- writes ----------------

def create_task(*, org_id: int, creator, title: str, description: str = "",
                instructions: str = "", deliverables: str = "", priority: str = "medium",
                category: str | None = None, start_on=None, due_at=None,
                estimate_hours=None, assignee_ids: list[int] | None = None,
                link_kind: str | None = None, link_id: str | None = None,
                assign_now: bool = True) -> dict:
    """Create a task and, by default, assign it.

    One transaction covering the task row, the assignee rows and the opening history entry. A
    task that exists with no assignee and no history because the second statement failed is a
    row nobody owns and nobody is told about, which is worse than no task at all.

    Assignees are filtered to active users **in this organisation**. The ids arrive from a form,
    so this is the boundary where a forged id from another tenant is dropped -- silently, because
    the alternative is an error message that confirms the id exists.
    """
    if not title.strip():
        raise HTTPException(400, "A task needs a title.")
    if priority not in PRIORITIES:
        raise HTTPException(400, f"Priority must be one of: {', '.join(PRIORITIES)}.")
    valid = _valid_assignees(org_id, assignee_ids or [])
    status = "awaiting_acceptance" if (assign_now and valid) else "draft"

    with tx() as c:
        task = tone(c, """INSERT INTO tasks (org_id, title, description, instructions,
                                 deliverables, priority, status, category, start_on, due_at,
                                 estimate_hours, created_by, link_kind, link_id)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                     (org_id, title.strip()[:300], description, instructions, deliverables,
                      priority, status, (category or "").strip()[:100] or None, start_on,
                      due_at, estimate_hours, creator["id"], link_kind, link_id))
        for user_id in valid:
            tq(c, """INSERT INTO task_assignees (task_id, user_id, role, added_by)
                     VALUES (%s, %s, 'holder', %s)
                     ON CONFLICT (task_id, user_id) DO NOTHING""",
               (task["id"], user_id, creator["id"]))
        tq(c, """INSERT INTO task_status_history (org_id, task_id, from_status, to_status,
                                                  actor_id, reason)
                 VALUES (%s, %s, NULL, %s, %s, 'Task created.')""",
           (org_id, task["id"], status, creator["id"]))
        tq(c, """INSERT INTO task_updates (org_id, task_id, user_id, kind, body, to_status)
                 VALUES (%s, %s, %s, 'system', %s, %s)""",
           (org_id, task["id"], creator["id"],
            f"Task created by {creator['name']}." if status == "draft"
            else f"Task created and assigned by {creator['name']}.", status))

    audit("task_created", f"task #{task['id']}", f"{title.strip()[:80]} ({priority})")
    if valid:
        _notify_assignment(task, valid, creator)
    return task


def _valid_assignees(org_id: int, ids) -> list[int]:
    """Active users in this organisation, from a caller-supplied id list.

    The organisation predicate is the tenant boundary for assignment. Returned in a stable
    order so a test and a rendering do not depend on set iteration order.
    """
    wanted = sorted({int(i) for i in ids if str(i).strip().isdigit()})
    if not wanted:
        return []
    return [r["id"] for r in q(
        "SELECT id FROM users WHERE org_id = %s AND active AND id = ANY(%s) ORDER BY id",
        (org_id, wanted))]


def transition(task_id: int, to_status: str, user, reason: str = "") -> dict:
    """Move a task, atomically, with history and notification. Raises on a refusal.

    Writes four things inside one transaction: the task row, a `task_status_history` row, a
    `task_updates` row so the change appears in the timeline between the notes it sits between,
    and -- on an acceptance or a decline -- the assignee's own decision timestamp.

    The status is re-read inside the transaction and the UPDATE carries `WHERE status = %s`. Two
    managers approving the same submission at the same moment would otherwise both pass
    `check_transition` and both write history; the guarded UPDATE means the second one changes
    no row and is told the task already moved.
    """
    org_id = user["org_id"]
    task = get_task(task_id, org_id)
    if task is None:
        raise HTTPException(404, "No such task.")
    ok, why = check_transition(task, to_status, user, reason)
    if not ok:
        raise HTTPException(403, why)

    move = TRANSITIONS[task["status"]][to_status]
    from_status = task["status"]
    # Only the deadline-bearing fields change meaning here; the rest are set by their own
    # handlers. `closed_at` is stamped on entry to a terminal status and never cleared, because
    # a reassigned task that was once revoked did close then, and that is a fact about its
    # history.
    with tx() as c:
        updated = tone(c, f"""
            UPDATE tasks SET status = %s,
                   submitted_at = CASE WHEN %s = 'submitted_for_review' THEN now()
                                       ELSE submitted_at END,
                   decided_at   = CASE WHEN %s = ANY(%s) THEN now() ELSE decided_at END,
                   decided_by   = CASE WHEN %s = ANY(%s) THEN %s ELSE decided_by END,
                   review_note  = CASE WHEN %s = ANY(%s) THEN %s ELSE review_note END,
                   decline_reason = CASE WHEN %s = 'rejected' AND %s = 'awaiting_acceptance'
                                         THEN %s ELSE decline_reason END,
                   closed_at    = CASE WHEN %s = ANY(%s) THEN now() ELSE closed_at END,
                   progress_pct = CASE WHEN %s = 'approved' THEN 100 ELSE progress_pct END,
                   updated_at = now()
             WHERE id = %s AND status = %s
         RETURNING *""",
            (to_status,
             to_status,
             to_status, _REVIEW_STATUSES, to_status, _REVIEW_STATUSES, user["id"],
             to_status, _REVIEW_STATUSES, reason.strip()[:2000] or None,
             to_status, from_status, reason.strip()[:2000] or None,
             to_status, sorted(TERMINAL),
             to_status,
             task_id, from_status))
        if updated is None:
            raise HTTPException(409, "Someone else changed this task a moment ago. Reload the "
                                     "page to see where it stands now.")
        tq(c, """INSERT INTO task_status_history (org_id, task_id, from_status, to_status,
                                                  actor_id, reason)
                 VALUES (%s,%s,%s,%s,%s,%s)""",
           (org_id, task_id, from_status, to_status, user["id"], reason.strip()[:2000] or None))
        tq(c, """INSERT INTO task_updates (org_id, task_id, user_id, kind, body, from_status,
                                           to_status)
                 VALUES (%s,%s,%s,'status',%s,%s,%s)""",
           (org_id, task_id, user["id"],
            f"{user['name']} → {STATUS_LABEL[to_status]}."
            + (f" {reason.strip()[:1000]}" if reason.strip() else ""),
            from_status, to_status))
        if to_status == "accepted":
            tq(c, """UPDATE task_assignees SET accepted_at = now(), declined_at = NULL,
                                               decline_reason = NULL
                      WHERE task_id = %s AND user_id = %s""", (task_id, user["id"]))
        elif to_status == "rejected" and from_status == "awaiting_acceptance":
            tq(c, """UPDATE task_assignees SET declined_at = now(), decline_reason = %s
                      WHERE task_id = %s AND user_id = %s""",
               (reason.strip()[:2000], task_id, user["id"]))
        # Rescheduling re-arms the deadline warnings via the due_at component of the alert key,
        # but a transition out of ACTIVE should stop them immediately rather than waiting for the
        # sweep to notice the status. Deleting the alert rows would lose the record that a
        # warning was sent, so the sweep's own status predicate is what stops them; nothing to do
        # here. Noted because its absence looks like an omission.

    audit(f"task_{to_status}", f"task #{task_id}", reason.strip()[:200])
    _notify_transition(updated, from_status, to_status, user, reason, move)
    return updated


#: Statuses that represent a review decision, and so stamp `decided_at`, `decided_by` and
#: `review_note`. Declared as a list because it is passed as a SQL array parameter.
_REVIEW_STATUSES = ["approved", "changes_requested", "rejected", "revoked"]


def add_update(task_id: int, user, *, kind: str, body: str, progress_pct: int | None = None,
               upload: UploadFile | None = None) -> dict:
    """Append one timeline entry, with an optional attachment, and notify the right people.

    The permission rule is deliberately broader than the transition rules: an assignee may post
    any update kind except `admin_feedback`, and a manager may post any kind on any task in the
    organisation. Commenting is not a state change, and a review that cannot ask a question
    until it has first taken the task back is a review nobody will use.

    `progress_pct` is written to the task as well as to the update row, because the task list
    needs the current value without aggregating the timeline, and the update row keeps the
    history that the task column overwrites.
    """
    org_id = user["org_id"]
    task = get_task(task_id, org_id)
    if task is None:
        raise HTTPException(404, "No such task.")
    if kind not in ("progress", "note", "blocker", "clarification", "admin_feedback"):
        raise HTTPException(400, f"{kind!r} is not an update kind a person can post.")
    assignees = live_assignee_ids(task_id)
    if kind == "admin_feedback" and not is_manager(user):
        raise HTTPException(403, "Only a manager or administrator can leave review feedback.")
    if user["id"] not in assignees and not is_manager(user):
        raise HTTPException(403, "You can only post updates on a task assigned to you.")
    if not body.strip() and upload is None and progress_pct is None:
        raise HTTPException(400, "Write something, set the progress, or attach a file.")
    if progress_pct is not None and not 0 <= int(progress_pct) <= 100:
        raise HTTPException(400, "Progress must be between 0 and 100.")

    stored = None
    if upload is not None and (upload.filename or "").strip():
        # Stored before the transaction, because a storage write is not transactional and a
        # rollback cannot unwrite it. An orphaned object with no row costs disk; a row pointing
        # at an object that was never written is a broken download link.
        stored = storage.save_stream(upload.file, org_id=org_id, kind="task",
                                     filename=upload.filename)

    with tx() as c:
        update = tone(c, """INSERT INTO task_updates (org_id, task_id, user_id, kind, body,
                                                      progress_pct)
                            VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
                      (org_id, task_id, user["id"], kind, body.strip()[:10000], progress_pct))
        if stored is not None:
            tq(c, """INSERT INTO task_attachments (org_id, task_id, update_id, filename, mime,
                                                   bytes, sha256, storage_key, uploaded_by)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
               (org_id, task_id, update["id"], stored.filename, stored.mime, stored.bytes,
                stored.sha256, stored.key, user["id"]))
        if progress_pct is not None:
            tq(c, "UPDATE tasks SET progress_pct = %s, updated_at = now() WHERE id = %s",
               (int(progress_pct), task_id))

    audit(f"task_update_{kind}", f"task #{task_id}",
          f"{len(body.strip())} chars" + (f", +{stored.filename}" if stored else ""))
    _notify_update(task, update, user, assignees)
    return update


def set_assignees(task_id: int, user, assignee_ids: list[int], *, reason: str = "") -> dict:
    """Reassign a task. Removed people keep their row, marked `removed_at`.

    The requirement that revocation must not erase history applies to reassignment for the same
    reason: who held a task and when is part of the record, and a DELETE here would make a six
    month old timeline unreadable -- the updates would have authors nobody could connect to the
    task.

    An assignee who is re-added after removal has their row revived with the acceptance cleared,
    so they are asked to accept again rather than inheriting a stale yes.
    """
    org_id = user["org_id"]
    task = get_task(task_id, org_id)
    if task is None:
        raise HTTPException(404, "No such task.")
    if not is_manager(user):
        raise HTTPException(403, "Only a manager or administrator can reassign a task.")
    valid = _valid_assignees(org_id, assignee_ids)
    if not valid:
        raise HTTPException(400, "Choose at least one person in your organisation.")
    before = live_assignee_ids(task_id)

    with tx() as c:
        tq(c, """UPDATE task_assignees SET removed_at = now()
                  WHERE task_id = %s AND removed_at IS NULL AND NOT (user_id = ANY(%s))""",
           (task_id, valid))
        for user_id in valid:
            tq(c, """INSERT INTO task_assignees (task_id, user_id, role, added_by)
                     VALUES (%s,%s,'holder',%s)
                     ON CONFLICT (task_id, user_id) DO UPDATE
                       SET removed_at = NULL, added_at = now(), added_by = EXCLUDED.added_by,
                           accepted_at = NULL, declined_at = NULL, decline_reason = NULL""",
               (task_id, user_id, user["id"]))
        added = [i for i in valid if i not in before]
        # A reassignment of a task that had been declined or revoked puts it back in the
        # acceptance queue; one that merely adds a colleague to live work leaves the status
        # alone. Guarded on the current status so this cannot resurrect an approved task.
        new_status = task["status"]
        if added and task["status"] in ("rejected", "revoked", "draft"):
            new_status = "awaiting_acceptance"
            tq(c, "UPDATE tasks SET status = %s, updated_at = now() WHERE id = %s",
               (new_status, task_id))
            tq(c, """INSERT INTO task_status_history (org_id, task_id, from_status, to_status,
                                                      actor_id, reason)
                     VALUES (%s,%s,%s,%s,%s,%s)""",
               (org_id, task_id, task["status"], new_status, user["id"],
                reason.strip()[:2000] or "Reassigned."))
        names = tq(c, "SELECT name FROM users WHERE id = ANY(%s) ORDER BY name", (valid,))
        tq(c, """INSERT INTO task_updates (org_id, task_id, user_id, kind, body)
                 VALUES (%s,%s,%s,'system',%s)""",
           (org_id, task_id, user["id"],
            f"{user['name']} reassigned this task to "
            + ", ".join(n["name"] for n in names)
            + (f". {reason.strip()[:500]}" if reason.strip() else ".")))

    audit("task_reassigned", f"task #{task_id}",
          f"{sorted(before)} -> {valid}" + (f": {reason.strip()[:120]}" if reason.strip() else ""))
    updated = get_task(task_id, org_id)
    newly = [i for i in valid if i not in before]
    if newly:
        _notify_assignment(updated, newly, user)
    return updated


def reschedule(task_id: int, user, *, due_at, start_on=None, reason: str = "") -> dict:
    """Change the deadline. Re-arms the warnings, by construction rather than by cleanup.

    `task_deadline_alerts` is keyed on (task_id, threshold, due_at), so a new deadline is a new
    key and every threshold is due again. A key of (task, threshold) alone would mean a task
    warned at 24 hours and then postponed by a week never warns again -- which is the bug this
    column arrangement exists to prevent.
    """
    org_id = user["org_id"]
    task = get_task(task_id, org_id)
    if task is None:
        raise HTTPException(404, "No such task.")
    if not is_manager(user):
        raise HTTPException(403, "Only a manager or administrator can change a deadline.")
    with tx() as c:
        updated = tone(c, """UPDATE tasks SET due_at = %s,
                                    start_on = coalesce(%s, start_on), updated_at = now()
                              WHERE id = %s AND org_id = %s RETURNING *""",
                       (due_at, start_on, task_id, org_id))
        tq(c, """INSERT INTO task_updates (org_id, task_id, user_id, kind, body)
                 VALUES (%s,%s,%s,'system',%s)""",
           (org_id, task_id, user["id"],
            f"{user['name']} moved the deadline to "
            + (due_at.strftime("%d %b %Y %H:%M") if hasattr(due_at, "strftime") else str(due_at))
            + (f". {reason.strip()[:500]}" if reason.strip() else ".")))
    audit("task_rescheduled", f"task #{task_id}", f"due {due_at}")
    _notify_simple(updated, live_assignee_ids(task_id), user,
                   kind="task_rescheduled", title=f"Deadline changed: {updated['title'][:80]}",
                   body=f"{user['name']} moved the deadline. {reason.strip()[:300]}")
    return updated


def set_priority(task_id: int, user, priority: str, *, reason: str = "") -> dict:
    org_id = user["org_id"]
    if priority not in PRIORITIES:
        raise HTTPException(400, f"Priority must be one of: {', '.join(PRIORITIES)}.")
    task = get_task(task_id, org_id)
    if task is None:
        raise HTTPException(404, "No such task.")
    if not is_manager(user):
        raise HTTPException(403, "Only a manager or administrator can change priority.")
    with tx() as c:
        updated = tone(c, """UPDATE tasks SET priority = %s, updated_at = now()
                              WHERE id = %s AND org_id = %s RETURNING *""",
                       (priority, task_id, org_id))
        tq(c, """INSERT INTO task_updates (org_id, task_id, user_id, kind, body)
                 VALUES (%s,%s,%s,'system',%s)""",
           (org_id, task_id, user["id"],
            f"{user['name']} changed priority from {PRIORITY_LABEL[task['priority']]} to "
            f"{PRIORITY_LABEL[priority]}."
            + (f" {reason.strip()[:500]}" if reason.strip() else "")))
    audit("task_priority_changed", f"task #{task_id}", f"{task['priority']} -> {priority}")
    return updated


def add_dependency(task_id: int, depends_on_id: int, user) -> None:
    """Record that `task_id` waits on `depends_on_id`, refusing a cycle.

    The self-reference is caught by `task_dependencies_not_self` in the schema. A longer cycle
    cannot be: a CHECK constraint sees one row. So the graph is walked here before the insert --
    if `task_id` is already reachable from `depends_on_id`, adding this edge closes a loop in
    which neither task can ever start.
    """
    org_id = user["org_id"]
    if not is_manager(user):
        raise HTTPException(403, "Only a manager or administrator can change dependencies.")
    if task_id == depends_on_id:
        raise HTTPException(400, "A task cannot depend on itself.")
    for tid in (task_id, depends_on_id):
        if get_task(tid, org_id) is None:
            raise HTTPException(404, "No such task.")
    if _reaches(depends_on_id, task_id):
        raise HTTPException(400, "That would create a circular dependency: the other task "
                                 "already waits on this one, directly or through a chain.")
    q("""INSERT INTO task_dependencies (task_id, depends_on_id, created_by)
         VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""", (task_id, depends_on_id, user["id"]))
    audit("task_dependency_added", f"task #{task_id}", f"depends on #{depends_on_id}")


def _reaches(start_id: int, target_id: int) -> bool:
    """Whether `target_id` is reachable from `start_id` along dependency edges.

    A recursive CTE rather than a Python walk, so the whole question is one round trip instead of
    one per level -- `db.q` opens a connection per statement, and a ten-deep chain walked in
    Python is ten connections. `UNION` (not `UNION ALL`) is what terminates the recursion if the
    existing graph already contains a cycle that an older revision of this code let in.
    """
    row = one("""WITH RECURSIVE reachable(id) AS (
                     SELECT depends_on_id FROM task_dependencies WHERE task_id = %s
                     UNION
                     SELECT d.depends_on_id FROM task_dependencies d
                       JOIN reachable r ON d.task_id = r.id
                 )
                 SELECT 1 AS hit FROM reachable WHERE id = %s LIMIT 1""",
              (start_id, target_id))
    return row is not None


def remove_dependency(task_id: int, depends_on_id: int, user) -> None:
    if not is_manager(user):
        raise HTTPException(403, "Only a manager or administrator can change dependencies.")
    if get_task(task_id, user["org_id"]) is None:
        raise HTTPException(404, "No such task.")
    q("DELETE FROM task_dependencies WHERE task_id = %s AND depends_on_id = %s",
      (task_id, depends_on_id))
    audit("task_dependency_removed", f"task #{task_id}", f"no longer depends on #{depends_on_id}")


# ---------------- notifications ----------------

def _link(task_id: int) -> str:
    return f"/admin/tasks/{task_id}"


def _notify_assignment(task, user_ids, actor) -> None:
    notify.notify(user_ids, category="task", kind="task_assigned",
                  title=f"New task: {task['title'][:80]}",
                  body=(f"{actor['name']} assigned this to you"
                        + (f", due {task['due_at']:%d %b %H:%M}" if task.get("due_at") else "")
                        + ". Accept it to start."),
                  link=_link(task["id"]), entity_type="task", entity_id=task["id"],
                  org_id=task["org_id"], exclude_user_id=actor["id"])


def _notify_transition(task, from_status, to_status, actor, reason, move) -> None:
    """Tell the people a status change concerns, and only them.

    Who that is depends on the direction. An assignee's decision is news for the creator and the
    managers; a review decision is news for the assignees. Sending both to everyone would make
    the notification list useless within a week, which is the real failure mode of a
    notification system rather than a missed message.
    """
    assignees = live_assignee_ids(task["id"])
    detail = f" {reason.strip()[:300]}" if reason.strip() else ""
    # Who hears about it depends on which side acted, not on which status was reached.
    audience = (_manager_ids(task["org_id"]) | {task["created_by"]}) \
        if move.actor == ACTOR_ASSIGNEE else (assignees | {task["created_by"]})
    title = f"{STATUS_LABEL[to_status]}: {task['title'][:70]}"
    # Phrased from the status rather than conjugated from the button label: "Request changes"
    # has no regular past tense, and a rule that guessed one produced "Request changesed".
    body = f"{actor['name']} moved this task to {STATUS_LABEL[to_status].lower()}.{detail}"
    notify.notify(audience, category="task", kind=f"task_{to_status}", title=title, body=body,
                  link=_link(task["id"]), entity_type="task", entity_id=task["id"],
                  org_id=task["org_id"], exclude_user_id=actor["id"])


def _notify_update(task, update, actor, assignees) -> None:
    """Notify on a timeline entry, plus anyone the body mentions.

    A mention reaches someone who is neither an assignee nor a manager, which is the point of
    one: pulling a colleague into a thread they are not otherwise party to. It is a separate
    `notify` call with its own kind so the mention is not silently swallowed by the
    `exclude_user_id` of the main audience, and so the recipient sees why they were told.
    """
    kind = update["kind"]
    audience = (assignees | {task["created_by"]}) if kind == "admin_feedback" \
        else (_manager_ids(task["org_id"]) | {task["created_by"]} | assignees)
    heading = {"progress": "Progress update", "note": "New note", "blocker": "Blocker reported",
               "clarification": "Question asked", "admin_feedback": "Review feedback"}[kind]
    notify.notify(audience, category="task", kind=f"task_{kind}",
                  title=f"{heading}: {task['title'][:70]}",
                  body=f"{actor['name']}: {(update['body'] or '')[:300]}",
                  link=_link(task["id"]), entity_type="task", entity_id=task["id"],
                  org_id=task["org_id"], exclude_user_id=actor["id"])
    mentioned = set(notify.mentioned_user_ids(update["body"] or "", task["org_id"])) - audience
    if mentioned:
        notify.notify(sorted(mentioned), category="task", kind="task_mention",
                      title=f"{actor['name']} mentioned you: {task['title'][:60]}",
                      body=(update["body"] or "")[:300], link=_link(task["id"]),
                      entity_type="task", entity_id=task["id"], org_id=task["org_id"],
                      exclude_user_id=actor["id"])


def _notify_simple(task, audience, actor, *, kind, title, body) -> None:
    notify.notify(audience, category="task", kind=kind, title=title, body=body,
                  link=_link(task["id"]), entity_type="task", entity_id=task["id"],
                  org_id=task["org_id"], exclude_user_id=actor["id"] if actor else None)


def _manager_ids(org_id: int) -> set[int]:
    """Everyone in the organisation who can act on any task: the escalation audience."""
    return {r["id"] for r in q(
        "SELECT id FROM users WHERE org_id = %s AND active AND role = ANY(%s)",
        (org_id, [r for r, rank in ROLE_RANK.items() if rank >= ROLE_RANK[MANAGER_ROLE]]))}


# ---------------- deadline sweep ----------------

#: (threshold name, hours before the deadline, escalate to managers). Ordered from earliest to
#: latest so the sweep fires the most specific threshold a task has crossed.
#:
#: The negative hour on 'overdue' is how "after the deadline" is expressed in the same arithmetic
#: as the warnings, instead of as a separate branch.
DEADLINE_THRESHOLDS: tuple[tuple[str, float, bool], ...] = (
    ("48h", 48.0, False),
    ("24h", 24.0, False),
    ("6h", 6.0, False),
    ("due", 0.0, False),
    ("overdue", -24.0, True),
)


@jobs.handler("task_deadline_sweep")
def deadline_sweep_job(job: dict) -> dict:
    return deadline_sweep()


def deadline_sweep(now: datetime | None = None) -> dict:
    """Warn about approaching and passed deadlines, once per threshold per deadline.

    The duplicate guard is the `task_deadline_alerts` primary key, (task_id, threshold, due_at),
    and the insert is what claims the right to notify: `ON CONFLICT DO NOTHING ... RETURNING`
    returns a row only when this threshold had not already fired for this deadline. So the sweep
    is safe to run every quarter hour, and safe to run twice at once -- the second caller's
    insert conflicts and it notifies nobody.

    Claiming before notifying rather than after is deliberate. A crash between the two loses one
    warning; the other order would re-send on every sweep until the write succeeded.
    """
    now = now or datetime.now(timezone.utc)
    sent = {name: 0 for name, _, _ in DEADLINE_THRESHOLDS}
    for name, hours, escalate in DEADLINE_THRESHOLDS:
        # A task is due for threshold `name` once it is inside the window and not yet inside the
        # next, tighter one -- otherwise a task created two hours before its deadline would fire
        # 48h, 24h and 6h all at once. `_window_floor` is the next threshold's boundary.
        cutoff = now + timedelta(hours=hours)
        floor = _window_floor(name, now)
        rows = q(f"""SELECT t.* FROM tasks t
                      WHERE t.due_at IS NOT NULL AND t.status = ANY(%s)
                        AND t.due_at <= %s {'AND t.due_at > %s' if floor else ''}
                      ORDER BY t.due_at LIMIT 500""",
                 (sorted(ACTIVE), cutoff, *( (floor,) if floor else () )))
        for task in rows:
            claimed = one("""INSERT INTO task_deadline_alerts (task_id, threshold, due_at)
                             VALUES (%s,%s,%s)
                             ON CONFLICT (task_id, threshold, due_at) DO NOTHING
                             RETURNING task_id""", (task["id"], name, task["due_at"]))
            if claimed is None:
                continue
            _deadline_notify(task, name, escalate)
            sent[name] += 1
    return {"notified": sent, "total": sum(sent.values())}


def _window_floor(name: str, now: datetime) -> datetime | None:
    """The lower edge of a threshold's window: the next tighter threshold's cutoff.

    Returns None for the tightest ('overdue'), which has no floor -- a task a month overdue
    should still be in the overdue set.
    """
    order = [n for n, _, _ in DEADLINE_THRESHOLDS]
    index = order.index(name)
    if index + 1 >= len(order):
        return None
    _, next_hours, _ = DEADLINE_THRESHOLDS[index + 1]
    return now + timedelta(hours=next_hours)


def _deadline_notify(task, threshold: str, escalate: bool) -> None:
    """One deadline notification. The dedupe key names the fact, not the attempt.

    `notifications.dedupe_key` carries the deadline as well as the threshold, matching the alert
    table's key, so a rescheduled task's fresh warning is not suppressed as a duplicate of the
    old one.
    """
    assignees = live_assignee_ids(task["id"])
    audience = set(assignees)
    if escalate:
        # Escalation is the requirement's "notify authorized managers about overdue work". It
        # happens on the overdue threshold only: escalating a 48-hour warning to management
        # would train everybody to ignore the channel.
        audience |= _manager_ids(task["org_id"]) | {task["created_by"]}
    if not audience:
        return
    words = {"48h": "due in 48 hours", "24h": "due in 24 hours", "6h": "due in 6 hours",
             "due": "due now", "overdue": "overdue"}[threshold]
    notify.notify(sorted(audience), category="task", kind=f"task_deadline_{threshold}",
                  title=f"{'Overdue' if threshold == 'overdue' else 'Deadline'}: "
                        f"{task['title'][:70]}",
                  body=f"This task is {words}"
                       + (f" (was due {task['due_at']:%d %b %H:%M})" if task.get("due_at") else "")
                       + f". It is currently {STATUS_LABEL[task['status']].lower()}.",
                  link=_link(task["id"]), entity_type="task", entity_id=task["id"],
                  # The deadline is part of the key, matching `task_deadline_alerts`, so a
                  # rescheduled task's fresh warning is not suppressed as a duplicate of the old
                  # one. `int(...timestamp())` and not a `%s` strftime code: that code is a
                  # platform extension, absent on Windows, where it raises "Invalid format
                  # string" -- which is how this line was found.
                  dedupe_key=(f"task:{task['id']}:deadline:{threshold}"
                              f":{int(task['due_at'].timestamp())}"),
                  org_id=task["org_id"])


@router.post("/tasks/deadline-sweep", dependencies=[Depends(require_key)])
def run_deadline_sweep():
    """The sweep's n8n entry point. Schedule it every 15 minutes.

    Also registered as a job handler above, so it can be queued like any other work. Two entry
    points, one implementation: an endpoint n8n can call directly without the queue's latency,
    and a job kind for when something else wants to trigger it.
    """
    return deadline_sweep()


# =============================================================================================
# Routes
# =============================================================================================
#
# Every handler takes `user=Depends(require_viewer)` and calls `require_org()`. The role floor is
# `viewer` because a member has to reach their own tasks; the real authorisation is in the
# functions above, which is where it belongs -- a route-level role check cannot express "the
# person this task is assigned to", and a module that tried would end up with two rule sets.
#
# No handler trusts a form field for identity or tenancy. The organisation comes from the
# session, the actor comes from the session, and an id in a path or a form is only ever used
# inside a query that also carries the organisation.


def _parse_datetime_local(raw: str):
    """A browser `datetime-local` value as an aware datetime, or None.

    The input has no timezone, and the organisation's display timezone is what the person typing
    it meant. Interpreted in that zone and converted, rather than stored naive: a naive value in
    a `TIMESTAMPTZ` column is read as UTC by PostgreSQL, which would silently move every deadline
    by the UTC offset -- five and a half hours, for the configured Asia/Kolkata.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        from zoneinfo import ZoneInfo

        naive = datetime.fromisoformat(raw)
        return naive.replace(tzinfo=ZoneInfo(TZ))
    except Exception:
        raise HTTPException(400, "That date and time could not be read. Use the date picker.")


def _parse_date(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError:
        raise HTTPException(400, "That date could not be read. Use the date picker.")


def _parse_hours(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise HTTPException(400, "Estimated hours must be a number.")
    if value < 0 or value > 10000:
        raise HTTPException(400, "Estimated hours must be between 0 and 10000.")
    return value


def _people(org_id: int) -> list[dict]:
    return q("""SELECT id, name, email, role FROM users
                 WHERE org_id = %s AND active ORDER BY name""", (org_id,))


def _categories(org_id: int) -> list[str]:
    return [r["category"] for r in q(
        "SELECT DISTINCT category FROM tasks WHERE org_id = %s AND category IS NOT NULL "
        "ORDER BY category", (org_id,))]


# ---------------- list views ----------------

@router.get("/admin/tasks", response_class=HTMLResponse)
def my_tasks(request: Request, user=Depends(require_viewer), status: str = "",
             priority: str = "", category: str = "", search: str = "", sort: str = "due",
             overdue: int = 0, page: int = 1, msg: str = "", error: str = ""):
    """My Tasks: everything assigned to the signed-in user."""
    org_id = require_org()
    page = max(1, int(page))
    rows = list_tasks(org_id, assignee_id=user["id"], status=status, priority=priority,
                      category=category, search=search, sort=sort, overdue_only=bool(overdue),
                      open_only=not status, limit=25, offset=(page - 1) * 25)
    counts = summary(org_id, user["id"])
    awaiting = list_tasks(org_id, assignee_id=user["id"], status="awaiting_acceptance", limit=10)
    changes = list_tasks(org_id, assignee_id=user["id"], status="changes_requested", limit=10)

    attention = ""
    if awaiting or changes:
        items = "".join(_attention_item(t) for t in (awaiting + changes))
        attention = ('<div class=card style="border-color:var(--warn)">'
                     '<b>Needs your decision</b><ul style="margin:8px 0 0 18px;padding:0">'
                     + items + '</ul></div>')

    kpis = [("Assigned to me", counts["mine_open"], ""),
            ("Awaiting my acceptance", counts["mine_awaiting"], "warn"),
            ("Overdue in the team", counts["overdue"], "bad"),
            ("Waiting for review", counts["in_review"], "")]
    return admin_page("My tasks", f"""
<div class=row style="justify-content:space-between"><h1>My tasks</h1>
{'<a class=btn href="/admin/tasks/new">+ New task</a>' if is_manager(user) else ''}</div>
{_flash(msg, error)}
<div class=grid>{_kpi_cards(kpis)}</div>
{attention}
{_filter_form(org_id, status, priority, category, search, sort, overdue, "/admin/tasks")}
{_task_table(rows, show_assignees=False)}
{_pager(rows, page, 25, "/admin/tasks", status=status, priority=priority, category=category,
        search=search, sort=sort, overdue=overdue)}
<p class=muted><a href="/admin/tasks/team">Team tasks</a> ·
<a href="/admin/tasks/calendar">Deadline calendar</a></p>""",
                      "tasks", notify.unread_count(user["id"]))


@router.get("/admin/tasks/team", response_class=HTMLResponse)
def team_tasks(user=Depends(require_viewer), status: str = "", priority: str = "",
               category: str = "", search: str = "", sort: str = "due", overdue: int = 0,
               assignee: int = 0, page: int = 1, msg: str = "", error: str = ""):
    """The administration dashboard: every task in the organisation, plus workload.

    Gated on `is_manager` inside the handler rather than by a route dependency, so the refusal
    can explain itself and point somewhere useful instead of being a bare 403.
    """
    org_id = require_org()
    if not is_manager(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot see the team's tasks. "
                                 f"Your own are at /admin/tasks.")
    page = max(1, int(page))
    rows = list_tasks(org_id, assignee_id=assignee or None, status=status, priority=priority,
                      category=category, search=search, sort=sort, overdue_only=bool(overdue),
                      open_only=not status, limit=50, offset=(page - 1) * 50)
    counts = summary(org_id, user["id"])
    review_queue = list_tasks(org_id, status="submitted_for_review", sort="created", limit=25)

    load_rows = "".join(_workload_row(w) for w in workload(org_id)) or \
        '<tr><td colspan=4 class=muted>Nobody has an assignment yet.</td></tr>'

    queue = "".join(
        f'<tr><td><a href="{_link(t["id"])}">{esc(t["title"])}</a></td>'
        f'<td class=muted>{esc(t["assignee_names"] or "")}</td>'
        f'<td class=muted>{esc(t["due_label"] or "no deadline")}</td></tr>'
        for t in review_queue) or \
        '<tr><td colspan=3 class=muted>Nothing waiting for review.</td></tr>'

    kpis = [("Open tasks", counts["open_total"], ""),
            ("Waiting for review", counts["in_review"], "warn"),
            ("Overdue", counts["overdue"], "bad"),
            ("Critical and open", counts["critical"], "bad")]
    people_opts = "".join(
        f'<option value="{p["id"]}" {"selected" if p["id"] == assignee else ""}>{esc(p["name"])}</option>'
        for p in _people(org_id))
    return admin_page("Team tasks", f"""
<div class=row style="justify-content:space-between"><h1>Team tasks</h1>
<a class=btn href="/admin/tasks/new">+ New task</a></div>
{_flash(msg, error)}
<div class=grid>{_kpi_cards(kpis)}</div>
<div class=two>
 <div class=card><b>Approval queue</b>
  <table><tr><th>Task</th><th>Who</th><th>Due</th></tr>{queue}</table></div>
 <div class=card><b>Workload</b>
  <table><tr><th>Person</th><th>Open</th><th>Overdue</th><th>In review</th></tr>{load_rows}</table></div>
</div>
{_filter_form(org_id, status, priority, category, search, sort, overdue, "/admin/tasks/team",
              extra=f'<div><label>Assignee</label><select name=assignee style="width:auto">'
                    f'<option value="0">anyone</option>{people_opts}</select></div>')}
{_task_table(rows, show_assignees=True)}
{_pager(rows, page, 50, "/admin/tasks/team", status=status, priority=priority,
        category=category, search=search, sort=sort, overdue=overdue, assignee=assignee)}""",
                      "tasks", notify.unread_count(user["id"]))


@router.get("/admin/tasks/calendar", response_class=HTMLResponse)
def calendar(user=Depends(require_viewer), weeks: int = 4):
    """Deadline calendar: upcoming deadlines grouped by day.

    A list grouped by date rather than a month grid. The question an operator has is "what lands
    this week and is anything late", and a grid of mostly-empty cells answers it worse while
    costing far more markup on a phone.
    """
    org_id = require_org()
    weeks = max(1, min(int(weeks), 12))
    mine = not is_manager(user)
    rows = q(f"""SELECT t.id, t.title, t.status, t.priority, t.due_at,
                        to_char(t.due_at AT TIME ZONE '{TZ}', 'YYYY-MM-DD') AS day,
                        to_char(t.due_at AT TIME ZONE '{TZ}', 'Dy DD Mon') AS day_label,
                        to_char(t.due_at AT TIME ZONE '{TZ}', 'HH24:MI') AS at,
                        (t.due_at < now()) AS overdue,
                        (SELECT string_agg(u.name, ', ' ORDER BY u.name)
                           FROM task_assignees a JOIN users u ON u.id = a.user_id
                          WHERE a.task_id = t.id AND a.removed_at IS NULL) AS assignee_names
                   FROM tasks t
                  WHERE t.org_id = %s AND t.due_at IS NOT NULL AND t.status = ANY(%s)
                    AND t.due_at < now() + make_interval(weeks => %s)
                    {'AND EXISTS (SELECT 1 FROM task_assignees a WHERE a.task_id = t.id '
                     'AND a.user_id = %s AND a.removed_at IS NULL)' if mine else ''}
                  ORDER BY t.due_at""",
             (org_id, sorted(ACTIVE), weeks, *((user["id"],) if mine else ())))

    days: dict[str, list] = {}
    for row in rows:
        days.setdefault(row["day_label"], []).append(row)
    blocks = "".join(
        f'<div class=card><b>{esc(label)}</b><table>' + "".join(
            f'<tr><td class=muted style="white-space:nowrap">{esc(t["at"])}</td>'
            f'<td><a href="{_link(t["id"])}">{esc(t["title"])}</a>'
            f'{" <span class=\"pill bad\">overdue</span>" if t["overdue"] else ""}'
            f'<div class=muted>{esc(t["assignee_names"] or "unassigned")} · '
            f'{esc(PRIORITY_LABEL[t["priority"]])} · {esc(STATUS_LABEL[t["status"]])}</div></td></tr>'
            for t in items) + '</table></div>'
        for label, items in days.items()) or \
        '<div class=card class=muted>No deadlines in this window.</div>'
    return admin_page("Deadline calendar", f"""<h1>Deadline calendar</h1>
<p class=muted>{'Your deadlines' if mine else "The team's deadlines"} for the next {weeks} weeks,
plus anything already overdue.</p>
<div class="card row">{''.join(
    f'<a class="btn ghost" href="?weeks={w}">{w} week{"s" if w > 1 else ""}</a>'
    for w in (1, 2, 4, 8))}</div>
{blocks}
<p class=muted><a href="/admin/tasks">My tasks</a>
{' · <a href="/admin/tasks/team">Team tasks</a>' if is_manager(user) else ''}</p>""",
                      "tasks", notify.unread_count(user["id"]))


# ---------------- create ----------------

@router.get("/admin/tasks/new", response_class=HTMLResponse)
def new_task_form(user=Depends(require_viewer), error: str = ""):
    org_id = require_org()
    if not is_manager(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot create tasks.")
    people = "".join(
        f'<label class=chk><input type=checkbox name=assignees value="{p["id"]}">'
        f'{esc(p["name"])} <span class=muted>{esc(p["role"])}</span></label>'
        for p in _people(org_id))
    priorities = "".join(
        f'<option value="{p}" {"selected" if p == "medium" else ""}>{PRIORITY_LABEL[p]}</option>'
        for p in PRIORITIES)
    categories = "".join(f'<option>{esc(c)}</option>' for c in _categories(org_id))
    return admin_page("New task", f"""<h1>New task</h1>{_flash("", error)}
<form method=post action="/admin/tasks" class=card>
  <label>Title</label><input name=title required maxlength=300 autofocus>
  <label style="display:block;margin-top:10px">Description — what the work is</label>
  <textarea name=description rows=4></textarea>
  <label style="display:block;margin-top:10px">Instructions — how it should be done</label>
  <textarea name=instructions rows=3></textarea>
  <label style="display:block;margin-top:10px">Expected deliverables — what review will check</label>
  <textarea name=deliverables rows=3></textarea>
  <div class=two style="margin-top:10px">
    <div><label>Priority</label><select name=priority>{priorities}</select></div>
    <div><label>Category — department, project or function</label>
      <input name=category list=task-categories maxlength=100>
      <datalist id=task-categories>{categories}</datalist></div>
  </div>
  <div class=two style="margin-top:10px">
    <div><label>Start date</label><input type=date name=start_on></div>
    <div><label>Deadline</label><input type="datetime-local" name=due_at></div>
  </div>
  <div style="margin-top:10px"><label>Estimated hours (optional)</label>
    <input name=estimate_hours inputmode=decimal placeholder="e.g. 6.5"></div>
  <div style="margin-top:14px"><label>Assign to</label><div>{people or
    '<span class=muted>No active people in your organisation yet.</span>'}</div></div>
  <label class=chk style="margin-top:10px"><input type=checkbox name=assign_now value=1 checked>
    Notify them now and ask them to accept</label>
  <div class=muted style="margin-top:6px">Leave that unchecked to keep it as a draft.</div>
  <div class=row style="margin-top:14px"><button>Create task</button>
    <a class="btn ghost" href="/admin/tasks/team">Cancel</a></div>
</form>""", "tasks", notify.unread_count(user["id"]))


@router.post("/admin/tasks")
async def create_task_route(request: Request, user=Depends(require_viewer)):
    org_id = require_org()
    if not is_manager(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot create tasks.")
    form = await request.form()
    task = create_task(
        org_id=org_id, creator=user,
        title=str(form.get("title") or ""),
        description=str(form.get("description") or "")[:20000],
        instructions=str(form.get("instructions") or "")[:20000],
        deliverables=str(form.get("deliverables") or "")[:20000],
        priority=str(form.get("priority") or "medium"),
        category=str(form.get("category") or ""),
        start_on=_parse_date(str(form.get("start_on") or "")),
        due_at=_parse_datetime_local(str(form.get("due_at") or "")),
        estimate_hours=_parse_hours(str(form.get("estimate_hours") or "")),
        assignee_ids=[str(v) for v in form.getlist("assignees")],
        assign_now=bool(form.get("assign_now")))
    return RedirectResponse(f"/admin/tasks/{task['id']}?msg=Task+created.", status_code=303)


# ---------------- detail ----------------

@router.get("/admin/tasks/{task_id}", response_class=HTMLResponse)
def task_detail(task_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    """The task workspace: everything about one task, and every action the viewer may take.

    Visibility is wider than the action rules: anyone in the organisation who can reach the
    admin area can read a task. Tasks are internal work, a hidden task cannot be collaborated
    on, and the sensitive operations are all writes, which are gated individually.
    """
    org_id = require_org()
    task = get_task(task_id, org_id)
    if task is None:
        raise HTTPException(404, "No such task.")
    assignees = task_assignees(task_id)
    live = {a["user_id"] for a in assignees if a["removed_at"] is None}
    moves = available_transitions(task, user, live)
    deps = dependencies(task_id)
    unmet = unmet_dependencies(task_id)
    overdue = is_overdue(task)
    can_post = user["id"] in live or is_manager(user)

    return admin_page(task["title"][:40], f"""
<div class=row style="justify-content:space-between;align-items:flex-start">
  <div><a href="/admin/tasks" class=muted>← My tasks</a>
    <h1 style="margin:6px 0 4px">{esc(task['title'])}</h1>
    <div class=muted>VQT-{task['id']:05d} · {_status_pill(task, overdue)} ·
      <span class="pill {_priority_class(task['priority'])}">{PRIORITY_LABEL[task['priority']]}</span>
      {f" · {esc(task['category'])}" if task['category'] else ""}</div></div>
</div>
{_flash(msg, error)}
{_unmet_warning(unmet)}
<div class=two>
  <div>
    {_detail_card(task, assignees, deps)}
    {_actions_card(task, moves)}
    {_update_form(task, can_post, is_manager(user))}
    {_timeline_card(task_id)}
  </div>
  <div>
    {_admin_card(task, org_id, live) if is_manager(user) else ''}
    {_history_card(task_id)}
  </div>
</div>""", "tasks", notify.unread_count(user["id"]))


@router.post("/admin/tasks/{task_id}/transition")
async def transition_route(task_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    to_status = str(form.get("to") or "")
    reason = str(form.get("reason") or "")
    # Started work on a task whose dependencies are not finished is a warning, not a refusal:
    # the manager who set the dependency may well want it started anyway, and a hard block here
    # would be a rule the UI could not explain its way out of.
    transition(task_id, to_status, user, reason)
    return RedirectResponse(
        f"/admin/tasks/{task_id}?msg={STATUS_LABEL.get(to_status, 'Updated').replace(' ', '+')}.",
        status_code=303)


@router.post("/admin/tasks/{task_id}/update")
async def update_route(task_id: int, user=Depends(require_viewer), kind: str = Form("progress"),
                       body: str = Form(""), progress: str = Form(""),
                       attachment: UploadFile | None = File(None)):
    require_org()
    pct = None
    if (progress or "").strip():
        try:
            pct = int(float(progress))
        except ValueError:
            raise HTTPException(400, "Progress must be a whole number between 0 and 100.")
    add_update(task_id, user, kind=kind, body=body, progress_pct=pct, upload=attachment)
    return RedirectResponse(f"/admin/tasks/{task_id}?msg=Update+posted.", status_code=303)


@router.post("/admin/tasks/{task_id}/admin")
async def admin_route(task_id: int, request: Request, user=Depends(require_viewer)):
    """Reassign, reschedule, reprioritise and dependency edits, from the manager panel."""
    require_org()
    form = await request.form()
    action = str(form.get("action") or "")
    reason = str(form.get("reason") or "")
    if action == "reassign":
        set_assignees(task_id, user, [str(v) for v in form.getlist("assignees")], reason=reason)
        done = "Reassigned."
    elif action == "reschedule":
        reschedule(task_id, user, due_at=_parse_datetime_local(str(form.get("due_at") or "")),
                   start_on=_parse_date(str(form.get("start_on") or "")), reason=reason)
        done = "Deadline+changed."
    elif action == "priority":
        set_priority(task_id, user, str(form.get("priority") or ""), reason=reason)
        done = "Priority+changed."
    elif action == "add_dependency":
        raw = str(form.get("depends_on") or "").strip()
        if not raw.isdigit():
            raise HTTPException(400, "Give the id of the task this one waits on, e.g. 41.")
        add_dependency(task_id, int(raw), user)
        done = "Dependency+added."
    elif action == "remove_dependency":
        remove_dependency(task_id, int(str(form.get("depends_on") or 0) or 0), user)
        done = "Dependency+removed."
    else:
        raise HTTPException(400, "Unknown action.")
    return RedirectResponse(f"/admin/tasks/{task_id}?msg={done}", status_code=303)


@router.get("/admin/tasks/{task_id}/attachment/{attachment_id}")
def download_attachment(task_id: int, attachment_id: int, user=Depends(require_viewer)):
    """Stream one attachment.

    The organisation, the task and the attachment id are all in the predicate. A row is reached
    only through the task it belongs to, in the tenant the session belongs to, so an id guessed
    from another organisation resolves to nothing rather than to somebody else's evidence.

    `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff` together: the stored
    MIME type is from our own allow-list, but an uploaded file is still attacker-controlled
    content served from our origin, and forcing a download rather than inline rendering is what
    keeps it from executing in the admin's session.
    """
    org_id = require_org()
    row = one("""SELECT a.* FROM task_attachments a JOIN tasks t ON t.id = a.task_id
                  WHERE a.id = %s AND a.task_id = %s AND t.org_id = %s""",
              (attachment_id, task_id, org_id))
    if row is None:
        raise HTTPException(404, "No such attachment.")
    try:
        stream = storage.open_stream(row["storage_key"])
    except storage.StorageError as exc:
        raise HTTPException(410, str(exc))
    quoted = row["filename"].replace('"', "")
    return StreamingResponse(stream, media_type=row["mime"], headers={
        "Content-Disposition": f'attachment; filename="{quoted}"',
        "Content-Length": str(row["bytes"]),
        "X-Content-Type-Options": "nosniff",
    })


# =============================================================================================
# Rendering helpers
# =============================================================================================

def _flash(msg: str, error: str) -> str:
    out = f'<div class=flash>{esc(msg)}</div>' if msg else ""
    return out + (f'<div class=badbox>{esc(error)}</div>' if error else "")


def _kpi_cards(kpis) -> str:
    return "".join(
        f'<div class="card kpi"><div class=l>{esc(label)}</div>'
        f'<div class=v{f" style=color:var(--{cls})" if cls and value else ""}>{value}</div></div>'
        for label, value, cls in kpis)


def _priority_class(priority: str) -> str:
    return {"critical": "bad", "high": "warn", "medium": "", "low": ""}[priority]


def _status_class(status: str) -> str:
    if status in ("approved",):
        return "ok"
    if status in ("rejected", "revoked", "cancelled", "blocked"):
        return "bad"
    if status in ("awaiting_acceptance", "changes_requested", "submitted_for_review", "on_hold"):
        return "warn"
    return ""


def _status_pill(task, overdue: bool) -> str:
    pill = (f'<span class="pill {_status_class(task["status"])}">'
            f'{esc(STATUS_LABEL[task["status"]])}</span>')
    return pill + (' <span class="pill bad">overdue</span>' if overdue else "")


def _attention_item(task) -> str:
    """One row of the "needs your decision" list on My Tasks."""
    due = f' · due {esc(task["due_label"])}' if task["due_label"] else ""
    return (f'<li><a href="{_link(task["id"])}">{esc(task["title"])}</a> '
            f'<span class="pill warn">{esc(STATUS_LABEL[task["status"]])}</span>{due}</li>')


def _workload_row(w) -> str:
    """One person's row in the workload table. Zero overdue renders as a plain 0, not a
    highlighted one: colour that appears on every row stops carrying information."""
    overdue = f'<b style="color:var(--bad)">{w["overdue_tasks"]}</b>' if w["overdue_tasks"] else "0"
    return (f'<tr><td>{esc(w["name"])}<div class=muted>{esc(w["role"])}</div></td>'
            f'<td>{w["open_tasks"]}</td><td>{overdue}</td><td>{w["in_review"]}</td></tr>')


def _task_row(task, show_assignees: bool) -> str:
    """One row of a task table. Split out of `_task_table` so the nested conditionals are
    statements with names rather than expressions buried in an f-string."""
    category = f' · {esc(task["category"])}' if task["category"] else ""
    assignee_cell = ""
    if show_assignees:
        assignee_cell = f'<td class=muted>{esc(task["assignee_names"] or "unassigned")}</td>'
    return (f'<tr><td><a href="{_link(task["id"])}">{esc(task["title"])}</a>'
            f'<div class=muted>VQT-{task["id"]:05d}{category}</div></td>'
            f'{assignee_cell}'
            f'<td>{_status_pill(task, task["overdue"])}</td>'
            f'<td><span class="pill {_priority_class(task["priority"])}">'
            f'{PRIORITY_LABEL[task["priority"]]}</span></td>'
            f'<td class=muted style="white-space:nowrap">{esc(task["due_label"] or "—")}</td>'
            f'<td style="min-width:90px">{_mini_progress(task["progress_pct"])}</td></tr>')


def _task_table(rows, *, show_assignees: bool) -> str:
    head = ("<tr><th>Task</th>" + ("<th>Assigned to</th>" if show_assignees else "")
            + "<th>Status</th><th>Priority</th><th>Due</th><th>Progress</th></tr>")
    columns = 6 if show_assignees else 5
    body = "".join(_task_row(t, show_assignees) for t in rows) or \
        f'<tr><td colspan={columns} class=muted>Nothing matches.</td></tr>'
    return f'<div class=card><table>{head}{body}</table></div>'


def _mini_progress(pct: int) -> str:
    return (f'<div style="height:8px;background:var(--chip);border-radius:5px;overflow:hidden">'
            f'<div style="width:{int(pct)}%;height:100%;background:var(--ok)"></div></div>'
            f'<div class=muted style="font-size:12px">{int(pct)}%</div>')


def _filter_form(org_id, status, priority, category, search, sort, overdue, action,
                 extra: str = "") -> str:
    status_opts = "".join(
        f'<option value="{s}" {"selected" if s == status else ""}>{esc(STATUS_LABEL[s])}</option>'
        for s in STATUSES)
    priority_opts = "".join(
        f'<option value="{p}" {"selected" if p == priority else ""}>{PRIORITY_LABEL[p]}</option>'
        for p in PRIORITIES)
    category_opts = "".join(
        f'<option value="{esc(c)}" {"selected" if c == category else ""}>{esc(c)}</option>'
        for c in _categories(org_id))
    sort_opts = "".join(
        f'<option value="{s}" {"selected" if s == sort else ""}>{s}</option>' for s in _SORTS)
    return f"""<form class="card row" method=get action="{action}" style="align-items:flex-end">
  <div style="flex:1;min-width:180px"><label>Search</label>
    <input name=search value="{esc(search)}" placeholder="title or description"></div>
  <div><label>Status</label><select name=status style="width:auto">
    <option value="">open only</option>{status_opts}</select></div>
  <div><label>Priority</label><select name=priority style="width:auto">
    <option value="">any</option>{priority_opts}</select></div>
  <div><label>Category</label><select name=category style="width:auto">
    <option value="">any</option>{category_opts}</select></div>
  <div><label>Sort</label><select name=sort style="width:auto">{sort_opts}</select></div>
  {extra}
  <label class=chk><input type=checkbox name=overdue value=1 {'checked' if overdue else ''}>
    Overdue only</label>
  <button class=ghost>Filter</button>
</form>"""


def _pager(rows, page: int, size: int, action: str, **params) -> str:
    bits = []
    keep = "&".join(f"{k}={esc(v)}" for k, v in params.items() if v not in ("", 0, None))
    if page > 1:
        bits.append(f'<a href="{action}?page={page - 1}&{keep}">← Previous</a>')
    if len(rows) == size:
        bits.append(f'<a href="{action}?page={page + 1}&{keep}">Next →</a>')
    return f'<div class="row muted">{" · ".join(bits)}</div>' if bits else ""


def _unmet_warning(unmet) -> str:
    if not unmet:
        return ""
    items = ", ".join(f'<a href="{_link(d["id"])}">VQT-{d["id"]:05d}</a> '
                      f'({esc(STATUS_LABEL[d["status"]])})' for d in unmet)
    return (f'<div class=warnbox>This task waits on work that is not approved yet: {items}. '
            f'It can still be started, but review will probably come back to this.</div>')


def _detail_card(task, assignees, deps) -> str:
    def section(label, value):
        return (f'<div style="margin-top:12px"><label>{label}</label>'
                f'<div style="white-space:pre-wrap">{esc(value)}</div></div>') if value else ""

    live = [a for a in assignees if a["removed_at"] is None]
    past = [a for a in assignees if a["removed_at"] is not None]
    people = "".join(
        f'<div>{esc(a["name"])} <span class=muted>{esc(a["email"])}</span> '
        + ('<span class="pill ok">accepted</span>' if a["accepted_at"]
           else '<span class="pill bad">declined</span>' if a["declined_at"]
           else '<span class="pill warn">not accepted yet</span>')
        + (f'<div class=muted>Reason: {esc(a["decline_reason"])}</div>'
           if a["decline_reason"] else "")
        + '</div>' for a in live) or '<div class=muted>Nobody is assigned.</div>'
    past_html = ("" if not past else
                 '<div class=muted style="margin-top:8px">Previously held by '
                 + ", ".join(esc(a["name"]) for a in past) + '</div>')
    dep_html = ""
    if deps["blocked_by"] or deps["blocks"]:
        def deplist(items):
            return ", ".join(f'<a href="{_link(d["id"])}">VQT-{d["id"]:05d}</a>' for d in items)
        dep_html = '<div style="margin-top:12px"><label>Dependencies</label><div class=muted>' \
            + (f'Waits on: {deplist(deps["blocked_by"])}. ' if deps["blocked_by"] else "") \
            + (f'Blocks: {deplist(deps["blocks"])}.' if deps["blocks"] else "") + '</div></div>'
    return f"""<div class=card>
  <label>Assigned to</label>{people}{past_html}
  {section("Description", task["description"])}
  {section("Instructions", task["instructions"])}
  {section("Expected deliverables", task["deliverables"])}
  <div class=two style="margin-top:12px">
    <div><label>Deadline</label><div>{esc(_fmt(task["due_at"]) or "none set")}</div></div>
    <div><label>Started / estimate</label><div class=muted>
      {esc(str(task["start_on"]) if task["start_on"] else "no start date")}
      {f' · {task["estimate_hours"]:g} h estimated' if task["estimate_hours"] else ""}</div></div>
  </div>
  <div style="margin-top:12px"><label>Progress</label>{_mini_progress(task["progress_pct"])}</div>
  {section("Review note", task["review_note"])}
</div>"""


def _fmt(value) -> str:
    return value.strftime("%d %b %Y %H:%M") if hasattr(value, "strftime") else ""


def _actions_card(task, moves) -> str:
    if not moves:
        return (f'<div class=card><b>No actions available</b><div class=muted>'
                f'This task is {esc(STATUS_LABEL[task["status"]].lower())}. '
                f'{"It is closed." if task["status"] in TERMINAL else "Nothing for your role to do right now."}'
                f'</div></div>')
    buttons = []
    for move in moves:
        cls = "ok" if move.to in ("approved", "accepted", "in_progress") else \
            "bad" if move.to in ("rejected", "revoked", "cancelled", "blocked") else "ghost"
        if move.requires_reason:
            buttons.append(f"""<details style="margin:6px 0">
  <summary class=muted style="cursor:pointer">{esc(move.label)}…</summary>
  <form method=post action="/admin/tasks/{task['id']}/transition" style="margin-top:8px">
    <input type=hidden name=to value="{move.to}">
    <label>Reason — the other person will read this</label>
    <textarea name=reason rows=3 required></textarea>
    <button class={cls} style="margin-top:8px">{esc(move.label)}</button>
  </form></details>""")
        else:
            buttons.append(f"""<form method=post action="/admin/tasks/{task['id']}/transition"
  style="display:inline-block;margin:0 6px 6px 0">
  <input type=hidden name=to value="{move.to}">
  <button class={cls}>{esc(move.label)}</button></form>""")
    return f'<div class=card><b>Actions</b><div style="margin-top:8px">{"".join(buttons)}</div></div>'


def _update_form(task, can_post: bool, manager: bool) -> str:
    if not can_post:
        return ('<div class=card><b>Updates</b><div class=muted>You can read this task but '
                'only the people it is assigned to, and managers, can post updates.</div></div>')
    kinds = [("progress", "Progress update"), ("note", "Note"), ("blocker", "Blocker"),
             ("clarification", "Question for the assigner")]
    if manager:
        kinds.append(("admin_feedback", "Review feedback"))
    options = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in kinds)
    return f"""<div class=card><b>Post an update</b>
<form method=post action="/admin/tasks/{task['id']}/update" enctype="multipart/form-data">
  <div class=two style="margin-top:8px">
    <div><label>Kind</label><select name=kind>{options}</select></div>
    <div><label>Progress % (optional)</label>
      <input name=progress inputmode=numeric placeholder="{task['progress_pct']}"></div>
  </div>
  <label style="display:block;margin-top:10px">What happened — mention a colleague with @name</label>
  <textarea name=body rows=4></textarea>
  <label style="display:block;margin-top:10px">Attach evidence (optional)</label>
  <input type=file name=attachment>
  <button style="margin-top:12px">Post update</button>
</form></div>"""


_TIMELINE_ICON = {"progress": "Progress", "note": "Note", "blocker": "Blocker",
                  "clarification": "Question", "admin_feedback": "Review feedback",
                  "status": "Status", "system": "System"}


def _timeline_card(task_id: int) -> str:
    rows = task_timeline(task_id)
    items = []
    for row in rows:
        files = row["files"] or []
        attachments = "".join(
            f'<div><a href="/admin/tasks/{task_id}/attachment/{f["id"]}">{esc(f["filename"])}</a>'
            f' <span class=muted>{_bytes(f["bytes"])}</span></div>' for f in files)
        pct = (f' <span class=pill>{row["progress_pct"]}%</span>'
               if row["progress_pct"] is not None else "")
        items.append(
            f'<div style="border-left:2px solid var(--line);padding:0 0 14px 12px;margin-left:4px">'
            f'<div class=muted>{esc(row["at"])} · <b>{esc(row["who"])}</b> · '
            f'{esc(_TIMELINE_ICON.get(row["kind"], row["kind"]))}{pct}</div>'
            f'<div style="white-space:pre-wrap;margin-top:2px">{esc(row["body"])}</div>'
            f'{attachments}</div>')
    return (f'<div class=card><b>Activity</b> <span class=muted>({len(rows)} entries, oldest '
            f'first)</span><div style="margin-top:10px">'
            f'{"".join(items) or "<span class=muted>Nothing yet.</span>"}</div></div>')


def _bytes(n) -> str:
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def _history_row(row) -> str:
    reason = f': {esc(row["reason"])}' if row["reason"] else ""
    was = esc(STATUS_LABEL.get(row["from_status"], row["from_status"] or "—"))
    now = esc(STATUS_LABEL.get(row["to_status"], row["to_status"]))
    return (f'<tr><td class=muted style="white-space:nowrap">{esc(row["at"])}</td>'
            f'<td>{was} → <b>{now}</b>'
            f'<div class=muted>{esc(row["who"])}{reason}</div></td></tr>')


def _history_card(task_id: int) -> str:
    rows = status_history(task_id)
    items = "".join(_history_row(r) for r in rows) or \
        '<tr><td class=muted>No transitions recorded.</td></tr>'
    return ('<div class=card><b>Status history</b><div class=muted>Kept in full. Revoking or '
            'rejecting a task never removes it.</div><table style="margin-top:8px">' + items
            + '</table></div>')


def _admin_card(task, org_id: int, live: set) -> str:
    """The manager panel: reassign, reschedule, reprioritise, dependencies."""
    people = "".join(
        f'<label class=chk><input type=checkbox name=assignees value="{p["id"]}"'
        f'{" checked" if p["id"] in live else ""}>{esc(p["name"])}</label>'
        for p in _people(org_id))
    priorities = "".join(
        f'<option value="{p}"{" selected" if p == task["priority"] else ""}>'
        f'{PRIORITY_LABEL[p]}</option>' for p in PRIORITIES)
    due_value = task["due_at"].strftime("%Y-%m-%dT%H:%M") if task["due_at"] else ""
    return f"""<div class=card><b>Manage</b>
<form method=post action="/admin/tasks/{task['id']}/admin" style="margin-top:10px">
  <input type=hidden name=action value=reassign>
  <label>Assigned to</label><div>{people}</div>
  <label style="display:block;margin-top:8px">Note (optional)</label>
  <input name=reason placeholder="why it is moving">
  <button class=ghost style="margin-top:8px">Save assignment</button>
</form>
<form method=post action="/admin/tasks/{task['id']}/admin" style="margin-top:14px">
  <input type=hidden name=action value=reschedule>
  <label>Deadline</label><input type="datetime-local" name=due_at value="{due_value}">
  <label style="display:block;margin-top:8px">Start date</label>
  <input type=date name=start_on value="{task['start_on'] or ''}">
  <label style="display:block;margin-top:8px">Note (optional)</label><input name=reason>
  <button class=ghost style="margin-top:8px">Save dates</button>
  <div class=muted style="margin-top:6px">Changing the deadline re-arms the warning
    notifications for the new date.</div>
</form>
<form method=post action="/admin/tasks/{task['id']}/admin" style="margin-top:14px">
  <input type=hidden name=action value=priority>
  <label>Priority</label><select name=priority>{priorities}</select>
  <button class=ghost style="margin-top:8px">Save priority</button>
</form>
<form method=post action="/admin/tasks/{task['id']}/admin" style="margin-top:14px">
  <input type=hidden name=action value=add_dependency>
  <label>This task waits on task id</label>
  <input name=depends_on inputmode=numeric placeholder="e.g. 41">
  <button class=ghost style="margin-top:8px">Add dependency</button>
</form></div>"""
