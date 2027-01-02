"""Human approval of one exact action.

An approval binds a person's decision to a payload hash. Executing it re-reads the stored arguments,
recomputes the hash and asks the policy engine again, so a change of tool version, allowlist, kill
switch or world state between the decision and the act stops the act.
"""
from __future__ import annotations

import json
from datetime import timedelta

from ..auth import audit
from ..db import one, q, tone, tq, tx
from . import config, lifecycle, policy_engine, schemas
from .tool_registry import Context, Tool


class ApprovalError(ValueError):
    pass


def payload_hash(tool_key: str, tool_version: int, args: dict) -> str:
    return schemas.digest({"tool": tool_key, "version": tool_version, "args": args})


def request(ctx: Context, tool: Tool, args: dict, *, idempotency_key: str, why: str) -> dict:
    """Ask for a decision. The executor has already refused arguments that hold a secret, so a
    reviewer sees exactly what will run."""
    evidence = q("""SELECT tool_key, id FROM agent_tool_calls WHERE run_id = %s AND status = 'ok'
                    AND NOT mutates ORDER BY id DESC LIMIT 8""", (ctx.run["id"],))
    summary = tool.summarise(args) if tool.summarise else tool.purpose
    # A rejected or expired request may be made again by a later attempt: one key per decision.
    n = one("SELECT count(*) AS n FROM agent_approvals WHERE idempotency_key LIKE %s",
            (idempotency_key + ":%",))["n"]
    row = one("""INSERT INTO agent_approvals (org_id, task_id, instance_id, run_id,
                   requested_by_agent, tool_key, tool_version, resource, args, payload_hash, summary,
                   risk, reason, evidence, impact, min_role, idempotency_key, policy_version,
                   expires_at)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now() + %s)
                 RETURNING *""",
              (ctx.org_id, ctx.task["task_id"], ctx.run["instance_id"], ctx.run["id"], ctx.agent_key,
               tool.key, tool.version, str(args.get("repository") or args.get("draft_id") or ""),
               json.dumps(args), payload_hash(tool.key, tool.version, args), summary[:600], tool.risk,
               f"{why} Task: {ctx.task['objective'][:300]}",
               json.dumps([{"tool": e["tool_key"], "call": e["id"]} for e in evidence]),
               tool.purpose, tool.min_role, f"{idempotency_key}:{n + 1}",
               policy_engine.policy_version(ctx.org_id),
               timedelta(hours=config.integer("AGENT_APPROVAL_TTL_HOURS"))))
    with tx() as c:
        lifecycle.event(c, org_id=ctx.org_id, task_id=ctx.task["task_id"], run_id=ctx.run["id"],
                        kind="approval_requested", actor_kind="agent", actor=ctx.agent_key,
                        detail={"approval_id": row["id"], "tool": tool.key}, needs_handling=True)
    return row


def current(approval_id: int) -> dict:
    """The approval, with an overdue one turned into an expired one first."""
    q("""UPDATE agent_approvals SET status = 'expired'
         WHERE id = %s AND status IN ('pending', 'approved') AND expires_at <= now()""",
      (approval_id,))
    row = one("SELECT * FROM agent_approvals WHERE id = %s", (approval_id,))
    if row is None:
        raise ApprovalError("No such approval.")
    return row


def decide(approval_id: int, user: dict, decision: str, comment: str = "", *,
           expected_hash: str = "") -> dict:
    """Record a signed-in person's decision. `expected_hash` is the hash the page displayed."""
    if decision not in ("approved", "rejected"):
        raise ApprovalError("Choose approve or reject.")
    if not user or not user.get("id"):
        raise ApprovalError("Only a signed-in person can decide.")
    row = current(approval_id)
    ok, why = policy_engine.may_approve(user, row)
    if not ok:
        raise ApprovalError(why)
    if row["status"] != "pending":
        raise ApprovalError(f"This request is already {row['status']}.")
    if expected_hash and expected_hash != row["payload_hash"]:
        raise ApprovalError("The request changed since you opened it. Reload and read it again.")
    if decision == "rejected" and not comment.strip():
        raise ApprovalError("Say why, so the agent can use the answer.")
    with tx() as c:
        done = tone(c, """UPDATE agent_approvals SET status = %s, decided_by = %s, decided_at = now(),
                                 comment = %s
                          WHERE id = %s AND status = 'pending' AND expires_at > now() RETURNING *""",
                    (decision, user["id"], comment.strip()[:1000], approval_id))
        if done is None:
            raise ApprovalError("Someone else decided this, or it expired.")
        lifecycle.event(c, org_id=row["org_id"], task_id=row["task_id"], run_id=row["run_id"],
                        kind=f"approval_{decision}", actor_kind="user", actor=str(user["id"]),
                        detail={"approval_id": approval_id, "payload_hash": row["payload_hash"]},
                        needs_handling=True)
    audit(f"agent_approval_{decision}", f"approval #{approval_id}",
          f"{row['tool_key']} {row['payload_hash'][:12]} {comment}", user=user)
    return done


def recheck(ctx: Context, tool: Tool | None, approval: dict) -> str | None:
    """Why an approved action must not run after all, or None."""
    if tool is None or tool.version != approval["tool_version"]:
        return "The tool changed after approval. Ask again."
    if payload_hash(tool.key, tool.version, approval["args"]) != approval["payload_hash"]:
        return "The stored arguments no longer match what was approved."
    if approval["decided_by"] is None or one(
            "SELECT 1 FROM users WHERE id = %s AND active", (approval["decided_by"],)) is None:
        return "The approver is no longer active."
    decision = policy_engine.decide(ctx.org_id, ctx.definition, ctx.task, tool.key)
    if decision.verdict == "deny":
        return f"Policy no longer allows this: {decision.reason}"
    return tool.revalidate(ctx, approval["args"]) if tool.revalidate else None


def claim(approval_id: int) -> bool:
    """Take the approval for execution, once. Claimed before the act, so a crash can lose an action
    (reported as unknown) but can never repeat one."""
    return one("""UPDATE agent_approvals SET status = 'executed', executed_at = now()
                  WHERE id = %s AND status = 'approved' AND expires_at > now() RETURNING id""",
               (approval_id,)) is not None


def invalidate(approval_id: int, why: str) -> None:
    q("""UPDATE agent_approvals SET status = 'invalidated', comment = left(comment || ' ' || %s, 1000)
         WHERE id = %s AND status = 'approved'""", (why, approval_id))


def withdraw(c, task_id: int) -> None:
    tq(c, """UPDATE agent_approvals SET status = 'cancelled'
             WHERE task_id = %s AND status IN ('pending', 'approved')""", (task_id,))


def inbox(org_id: int, *, status: str = "pending", risk: str = "", limit: int = 50,
          offset: int = 0) -> list[dict]:
    q("""UPDATE agent_approvals SET status = 'expired'
         WHERE org_id = %s AND status = 'pending' AND expires_at <= now()""", (org_id,))
    return q("""SELECT p.*, t.title AS task_title, u.name AS decided_by_name, d.name AS agent_name
                FROM agent_approvals p JOIN tasks t ON t.id = p.task_id
                LEFT JOIN users u ON u.id = p.decided_by
                LEFT JOIN agent_definitions d ON d.org_id = p.org_id
                                             AND d.agent_key = p.requested_by_agent
                WHERE p.org_id = %s AND (%s = '' OR p.status = %s) AND (%s = '' OR p.risk = %s)
                ORDER BY p.status = 'pending' DESC, p.requested_at DESC LIMIT %s OFFSET %s""",
             (org_id, status, status, risk, risk, limit, offset))
