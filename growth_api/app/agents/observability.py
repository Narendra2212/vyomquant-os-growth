"""Notifications, timelines and the figures about the agents themselves.

A figure nobody recorded is None and shows as "not available". Estimated cost is labelled as such.
"""
from __future__ import annotations

from typing import Any

from .. import notify
from ..auth import ROLE_RANK
from ..db import one, q


def _people(org_id: int, role: str = "admin") -> list[int]:
    return [r["id"] for r in q("SELECT id, role FROM users WHERE org_id = %s AND active", (org_id,))
            if ROLE_RANK[r["role"]] >= ROLE_RANK[role]]


def tell_owners(org_id: int, *, title: str, body: str, link: str, dedupe: str,
                role: str = "admin", kind: str = "agent_update") -> int:
    return len(notify.notify(_people(org_id, role), category="system", kind=kind, title=title,
                             body=body, link=link, dedupe_key=dedupe, org_id=org_id,
                             entity_type="agent_task"))


def tell_approvers(approval_id: int) -> None:
    row = one("SELECT * FROM agent_approvals WHERE id = %s", (approval_id,))
    if row["status"] == "pending":
        tell_owners(row["org_id"], title=f"Approval needed: {row['summary'][:120]}",
                    body=f"{row['requested_by_agent'].replace('_', ' ')} asks. Risk: {row['risk']}. "
                         f"Expires {row['expires_at']:%d %b %H:%M} UTC.",
                    link=f"/admin/company/approvals/{approval_id}", role=row["min_role"],
                    dedupe=f"agent-approval:{approval_id}", kind="agent_approval")


def tell_trouble(task: dict) -> None:
    title = one("SELECT title FROM tasks WHERE id = %s", (task["task_id"],))["title"]
    what = {"needs_human": "needs you", "failed": "failed", "expired": "ran out of time"}
    tell_owners(task["org_id"], title=f"Agent task {what[task['state']]}: {title[:120]}",
                body=task["state_reason"], link=f"/admin/company/activity/{task['task_id']}",
                dedupe=f"agent-task:{task['task_id']}:{task['state']}:{task['updated_at'].timestamp():.0f}",
                kind="agent_trouble")


def tell_done(task: dict) -> None:
    """Tell the person who asked, and only them."""
    row = one("""SELECT t.title, t.created_by, u.active FROM tasks t JOIN users u ON u.id = t.created_by
                 WHERE t.id = %s""", (task["task_id"],))
    if row["active"]:
        notify.notify([row["created_by"]], category="system", kind="agent_done",
                      title=f"Finished: {row['title'][:150]}",
                      body=str((task["outcome"] or {}).get("summary", ""))[:500],
                      link=f"/admin/company/activity/{task['task_id']}", org_id=task["org_id"],
                      entity_type="agent_task", entity_id=task["task_id"],
                      dedupe_key=f"agent-done:{task['task_id']}:{task['finished_at'].timestamp():.0f}")


#: Open items of docs/security-audit-2026-12.md. Kept here because the web image has no docs folder.
FINDINGS: tuple[tuple[str, str, str, str], ...] = (
    ("4b", "GuardDuty findings alert nobody", "high",
     "Add an EventBridge rule that sends medium and high findings to an SNS topic."),
    ("5", "No account-level S3 public-access block", "medium",
     "Turn on the account-level block. Every bucket already has its own."),
    ("6", "EBS default encryption is off", "medium",
     "Turn it on in ap-south-1 and us-east-1. It affects new volumes only."),
    ("8", "Two administrator IAM users with long-lived keys and no MFA", "high",
     "Deactivate the finished migration user, narrow the deploy user or use a role, and add MFA."),
    ("9", "The github-actions user has two active keys", "high",
     "Move the CloudFront pipeline to OIDC, then delete both keys."),
    ("10", "Container images run as root", "medium",
     "Add a non-root user to the Dockerfiles after a staging test of file permissions."),
)


def security_findings(org_id: int) -> list[dict[str, Any]]:
    tasks = {r["dedupe_key"]: r for r in q(
        """SELECT dedupe_key, task_id, state FROM agent_tasks WHERE org_id = %s
           AND dedupe_key LIKE 'intake:security-finding:%%'""", (org_id,))}
    out = []
    for key, title, severity, fix in FINDINGS:
        task = tasks.get(f"intake:security-finding:{key}")
        out.append({"finding": key, "title": title, "severity": severity, "fix": fix,
                    "task_id": task["task_id"] if task else None,
                    "task_state": task["state"] if task else "not tracked"})
    return out


def track_findings(org_id: int, user: dict) -> int:
    """Turn each open finding into a tracked task. Assessing is the agent's work; fixing is a
    person's, because every one of these changes the production account."""
    from . import orchestrator

    made = 0
    for key, title, severity, fix in FINDINGS:
        _, created = orchestrator.submit(
            org_id, user=user, task_type="security_review", source="security_audit",
            title=f"Security finding {key}: {title}",
            objective=f"Security audit finding {key}: {title}. Recommended change: {fix} Prepare the "
                      "steps, checks and rollback for the person who will make this change. Do not "
                      "report the finding as fixed.",
            acceptance=["The steps, the check after each step and the rollback are written",
                        "The result says that a person must make the change"],
            risk="medium", priority="high" if severity == "high" else "medium",
            idempotency_key=f"security-finding:{key}")
        made += created
    return made


def timeline(task_id: int) -> dict[str, list[dict]]:
    return {
        "events": q("""SELECT e.*, u.name AS user_name FROM agent_events e
                       LEFT JOIN users u ON e.actor_kind = 'user' AND e.actor ~ '^[0-9]+$'
                                        AND u.id = e.actor::bigint
                       WHERE task_id = %s ORDER BY id""", (task_id,)),
        "runs": q("SELECT * FROM agent_runs WHERE task_id = %s ORDER BY attempt", (task_id,)),
        "steps": q("""SELECT s.*, r.attempt FROM agent_run_steps s JOIN agent_runs r ON r.id = s.run_id
                      WHERE r.task_id = %s ORDER BY s.id""", (task_id,)),
        "calls": q("SELECT * FROM agent_tool_calls WHERE task_id = %s ORDER BY id", (task_id,)),
        "instances": q("""SELECT i.*, u.name AS assigned_by_name FROM agent_instances i
                          LEFT JOIN users u ON u.id = i.assigned_by
                          WHERE task_id = %s ORDER BY i.id""", (task_id,)),
        "approvals": q("SELECT * FROM agent_approvals WHERE task_id = %s ORDER BY id", (task_id,)),
        "evaluations": q("SELECT * FROM agent_evaluations WHERE task_id = %s ORDER BY id", (task_id,)),
        "documents": q("""SELECT id, kind, title, review, created_at FROM agent_artifacts
                          WHERE task_id = %s ORDER BY id""", (task_id,)),
    }


def performance(org_id: int, days: int = 30) -> dict[str, Any]:
    """How the agents did. Rates carry their counts; a rate of nothing is None."""
    tasks = one("""SELECT count(*) FILTER (WHERE state = 'completed') AS completed,
                          count(*) FILTER (WHERE state = 'partially_completed') AS partial,
                          count(*) FILTER (WHERE state IN ('failed', 'expired')) AS failed,
                          count(*) FILTER (WHERE state = 'needs_human') AS needs_human,
                          percentile_cont(0.5) WITHIN GROUP (ORDER BY
                            extract(epoch FROM finished_at - created_at))
                            FILTER (WHERE state = 'completed') AS median_seconds
                   FROM agent_tasks WHERE org_id = %s
                     AND created_at >= now() - make_interval(days => %s)""", (org_id, days))
    runs = one("""SELECT count(*) AS total, count(*) FILTER (WHERE attempt > 1) AS retries
                  FROM agent_runs WHERE org_id = %s
                    AND created_at >= now() - make_interval(days => %s)""", (org_id, days))
    checks = one("""SELECT count(*) FILTER (WHERE verdict = 'pass') AS passed, count(*) AS total
                    FROM agent_evaluations WHERE org_id = %s AND run_id IS NOT NULL
                      AND created_at >= now() - make_interval(days => %s)""", (org_id, days))
    decisions = one("""SELECT count(*) FILTER (WHERE status IN ('approved', 'executed')) AS approved,
                              count(*) FILTER (WHERE status = 'rejected') AS rejected,
                              count(*) FILTER (WHERE status = 'expired') AS expired
                       FROM agent_approvals WHERE org_id = %s
                         AND requested_at >= now() - make_interval(days => %s)""", (org_id, days))
    tools = q("""SELECT tool_key, count(*) AS calls, count(*) FILTER (WHERE status = 'ok') AS ok,
                        count(*) FILTER (WHERE status = 'denied') AS denied,
                        count(*) FILTER (WHERE status IN ('error', 'unknown')) AS failed,
                        round(avg(latency_ms)) AS latency_ms
                 FROM agent_tool_calls WHERE org_id = %s
                   AND created_at >= now() - make_interval(days => %s)
                 GROUP BY tool_key ORDER BY calls DESC LIMIT 50""", (org_id, days))
    agents = q("""SELECT i.agent_key, count(*) AS tasks,
                         count(*) FILTER (WHERE a.state = 'completed') AS completed,
                         count(*) FILTER (WHERE a.state IN ('failed', 'expired')) AS failed,
                         sum(a.spent_usd) AS spent_usd
                  FROM agent_tasks a JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                  WHERE a.org_id = %s AND a.created_at >= now() - make_interval(days => %s)
                  GROUP BY i.agent_key ORDER BY tasks DESC""", (org_id, days))
    ended = tasks["completed"] + tasks["partial"] + tasks["failed"]
    return {"window_days": days, "tasks": tasks, "runs": runs, "decisions": decisions,
            "completion_rate": tasks["completed"] / ended if ended else None,
            "verification_pass_rate": checks["passed"] / checks["total"] if checks["total"] else None,
            "verifications": checks["total"], "tools": tools, "agents": agents}


def usage(org_id: int, days: int = 30) -> dict[str, Any]:
    from . import config, cost_manager

    rows = q("""SELECT provider, model, tier, cost_basis, count(*) AS calls,
                       count(*) FILTER (WHERE NOT ok) AS failed, sum(input_tokens) AS input_tokens,
                       sum(cached_tokens) AS cached_tokens, sum(output_tokens) AS output_tokens,
                       round(avg(latency_ms)) AS latency_ms, sum(cost_usd) AS cost_usd
                FROM agent_provider_usage WHERE org_id = %s
                  AND created_at >= now() - make_interval(days => %s)
                GROUP BY provider, model, tier, cost_basis ORDER BY cost_usd DESC NULLS LAST""",
             (org_id, days))
    departments = q("""SELECT department, sum(cost_usd) AS cost_usd, count(*) AS calls
                       FROM agent_provider_usage WHERE org_id = %s
                         AND created_at >= now() - make_interval(days => %s)
                       GROUP BY department ORDER BY cost_usd DESC NULLS LAST""", (org_id, days))
    spent = cost_manager.spent(org_id)
    return {"window_days": days, "by_model": rows, "by_department": departments,
            "today_usd": spent["day"], "month_usd": spent["month"],
            "daily_budget_usd": config.money("AGENT_DAILY_BUDGET_USD"),
            "monthly_budget_usd": config.money("AGENT_MONTHLY_BUDGET_USD"),
            "note": "Estimated from published rates unless the basis says provider_reported. "
                    "An empty cost means no rate is known for the model."}
