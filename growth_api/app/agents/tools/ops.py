"""This deployment's own health, and the security findings still open."""
from __future__ import annotations

from ... import readiness
from ...db import one, q
from .. import observability
from ..schemas import i, obj
from ..tool_registry import Context, Tool, register
from .common import now, plain


def health() -> dict:
    jobs = q("SELECT status, count(*) AS n FROM jobs GROUP BY status")
    stuck = one("""SELECT count(*) AS n FROM jobs WHERE status = 'running'
                   AND locked_at < now() - interval '30 minutes'""")["n"]
    workers = q("SELECT worker_id, kinds, seen_at FROM worker_heartbeats ORDER BY seen_at DESC LIMIT 10")
    return plain({"jobs": {r["status"]: r["n"] for r in jobs}, "stuck_jobs": stuck,
                  "workers": workers, "integrations": readiness.summary()})


def _health(ctx: Context, args: dict) -> dict:
    return {"health": health(), "read_at": now(),
            "gaps": ["Covers Growth OS only. Use saas.platform_health for the product."]}


def _findings(ctx: Context, args: dict) -> dict:
    return {"findings": plain(observability.security_findings(ctx.org_id)),
            "source": "docs/security-audit-2026-12.md"}


def _failures(ctx: Context, args: dict) -> dict:
    rows = q("""SELECT kind, count(*) AS n, max(updated_at) AS latest,
                       left(max(last_error), 300) AS sample FROM jobs
                WHERE status IN ('failed', 'dead') AND created_at > now() - make_interval(hours => %s)
                GROUP BY kind ORDER BY n DESC LIMIT 30""", (args.get("hours", 24),))
    return {"failures": plain(rows)}


register(Tool("ops.growth_health", "Health of Growth OS: job queue, workers and integrations.",
              obj(()), {"health": "object", "read_at": "string", "gaps": "array"}, _health,
              "devops"))
register(Tool("ops.failed_jobs", "Background jobs that failed, by kind, with a sample error.",
              obj((), hours=i(low=1, high=720)), {"failures": "array"}, _failures, "devops"))
register(Tool("ops.security_findings", "Open security findings and the task tracking each one.",
              obj(()), {"findings": "array", "source": "string"}, _findings, "security",
              data_class="confidential"))
