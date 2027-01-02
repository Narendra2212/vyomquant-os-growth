"""AWS: contract only. The web image carries no AWS SDK and no credentials, by design, so these are
declared, shown as unavailable, and never offered to a model. Connecting them needs a read-only role
and an adapter; docs/ai-company-os/TOOL_CATALOG.md lists the exact permissions. There is no deploy
tool, staging included.
"""
from __future__ import annotations

from ..schemas import i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register


def _absent(ctx: Context, args: dict) -> dict:
    raise ToolFailure("not_connected", "No AWS adapter is installed.")


for key, purpose, args in (
    ("aws.service_status", "ECS service, task and deployment state.", obj((), service=s(max=100))),
    ("aws.list_alarms", "CloudWatch alarms and their state.", obj(())),
    ("aws.cost_summary", "Cost by service.", obj((), days=i(low=1, high=90))),
    ("aws.search_logs", "Redacted error lines from one log group.",
     obj(("group",), group=s(max=200), minutes=i(low=5, high=1440))),
):
    register(Tool(key, purpose, args, {}, _absent, "devops", scopes=("aws:read",), external=True,
                  availability="contract"))
