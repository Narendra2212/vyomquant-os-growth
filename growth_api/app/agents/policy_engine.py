"""Whether an agent may use a tool now. Decided here, in code, from database rows and settings.

Nothing a model writes is an input to a decision: not a claimed permission, not a claimed approval,
not text found in a web page or a ticket.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..auth import ROLE_RANK
from ..db import one, q
from . import config
from .tool_registry import Tool, get, status

RISK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_FLAG = {"financial_mutation": "AGENT_ALLOW_FINANCIAL_MUTATIONS",
         "trading_mutation": "AGENT_ALLOW_TRADING_MUTATIONS",
         "deploy_staging": "AGENT_ALLOW_STAGING_DEPLOY",
         "deploy_production": "AGENT_ALLOW_PRODUCTION_DEPLOY"}


@dataclass(frozen=True, slots=True)
class Decision:
    verdict: str            # allow | approve | deny
    code: str
    reason: str


def policy_version(org_id: int) -> int:
    row = one("SELECT max(version) AS v FROM agent_policy_versions WHERE org_id = %s", (org_id,))
    return row["v"] or 1


def switches(org_id: int) -> list[dict]:
    return q("""SELECT s.*, u.name AS changed_by_name FROM agent_kill_switches s
                LEFT JOIN users u ON u.id = s.changed_by
                WHERE s.org_id = %s ORDER BY s.active DESC, s.scope, s.target""", (org_id,))


def switch_on(org_id: int, scope: str, target: str = "*") -> bool:
    return one("""SELECT 1 FROM agent_kill_switches
                  WHERE org_id = %s AND active AND (scope = 'all' OR (scope = %s AND target = %s))""",
               (org_id, scope, target)) is not None


def set_switch(org_id: int, scope: str, target: str, active: bool, *, user: dict,
               reason: str) -> dict:
    """A person's act. Agents have no tool that reaches this function."""
    from ..auth import audit

    row = one("""INSERT INTO agent_kill_switches (org_id, scope, target, active, reason, changed_by)
                 VALUES (%s,%s,%s,%s,%s,%s)
                 ON CONFLICT (org_id, scope, target) DO UPDATE SET active = EXCLUDED.active,
                   reason = EXCLUDED.reason, changed_by = EXCLUDED.changed_by, changed_at = now()
                 RETURNING *""", (org_id, scope, target or "*", active, reason[:500], user["id"]))
    audit("agent_switch_on" if active else "agent_switch_off", f"{scope}:{target or '*'}", reason,
          user=user)
    return row


def halted(org_id: int, definition: dict) -> str | None:
    """Why this agent may not run at all, or None."""
    if definition["status"] != "active":
        return f"{definition['name']} is {definition['status']}."
    if switch_on(org_id, "department", definition["department"]):
        return f"The {definition['department'].replace('_', ' ')} department is stopped."
    if switch_on(org_id, "agent", definition["agent_key"]):
        return f"{definition['name']} is stopped."
    return None


def granted_tools(definition: dict, task: dict) -> set[str]:
    """Definition allowlist AND task grants. A task can only narrow."""
    allowed = set(definition["config"]["tools"])
    grants = task.get("tool_grants")
    return allowed if grants is None else allowed & set(grants)


def decide(org_id: int, definition: dict, task: dict, tool_key: str, *,
           tainted: bool = False) -> Decision:
    tool = get(tool_key)
    if tool is None:
        return Decision("deny", "unknown_tool", "There is no such tool.")
    reason = halted(org_id, definition)
    if reason:
        return Decision("deny", "halted", reason)
    if switch_on(org_id, "tool", tool.key):
        return Decision("deny", "tool_stopped", "This tool is switched off.")
    if tool.key not in granted_tools(definition, task):
        return Decision("deny", "not_allowed", "This tool is not on your list for this task.")
    if status(tool) != "available":
        return Decision("deny", status(tool), "This tool is not connected on this deployment.")
    if not tool.mutates:
        return Decision("allow", "read", "Read-only.")
    return _mutation(org_id, definition, tool, tainted)


def _mutation(org_id: int, definition: dict, tool: Tool, tainted: bool) -> Decision:
    if definition["autonomy"] < tool.min_autonomy:
        return Decision("deny", "autonomy", f"This needs autonomy level {tool.min_autonomy}.")
    flag = _FLAG.get(tool.category)
    if flag and not config.flag(flag):
        return Decision("deny", "category_disabled", f"{flag} is false.")
    if switch_on(org_id, "emergency") and (tool.external or tool.category != "internal"):
        return Decision("deny", "emergency", "Emergency mode: outside changes are stopped.")
    if flag or tool.approval == "always" or RISK[tool.risk] >= RISK["high"]:
        return Decision("approve", "always", "A person approves this every time.")
    if tool.external and (config.flag("AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS") or tainted
                          or definition["autonomy"] < 3):
        return Decision("approve", "external", "A person approves changes outside this system.")
    return Decision("allow", "internal_write", "A reversible change inside this system.")


def may_approve(user: dict, approval: dict) -> tuple[bool, str]:
    if int(user.get("org_id") or 0) != approval["org_id"]:
        return False, "That approval belongs to another organisation."
    if ROLE_RANK[user["role"]] < ROLE_RANK[approval["min_role"]]:
        return False, f"This needs the {approval['min_role']} role or higher."
    return True, ""
