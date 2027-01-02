"""What the job queue calls: runs, the sweep, the SaaS feed and retention.

Imported by jobs.register_handlers, which also registers the handlers of the modules below.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from ..db import one, q
from . import config, feed, orchestrator, registry, runtime

log = logging.getLogger(__name__)


def setup() -> None:
    """Seed definitions at startup. A failure is logged; the rest of the app must still start."""
    try:
        for org in q("SELECT id FROM organisations WHERE active"):
            counts = registry.seed(org["id"])
            if counts["added"] or counts["updated"]:
                log.info("agent definitions for organisation %s: %s", org["id"], counts)
    except Exception:  # noqa: BLE001
        log.exception("agent definitions could not be seeded")
    for problem in config.problems():
        log.warning("agent settings: %s", problem)


def sweep() -> None:
    if config.runtime_enabled():
        orchestrator.sweep()
        feed.pull()
        purge()


def purge() -> int:
    """Delete conversation leftovers and old operating detail once a day.

    Tasks, approvals, assignments, evaluations and spend are kept: they are the record of who decided
    what. What goes is tool results and step detail past the retention period, and expired memory.
    """
    due = one("""INSERT INTO agent_feed_cursors (name, last_ok_at) VALUES ('retention', now())
                 ON CONFLICT (name) DO UPDATE SET last_ok_at = now()
                   WHERE agent_feed_cursors.last_ok_at < now() - interval '1 day' RETURNING name""")
    if due is None:
        return 0
    age = timedelta(days=config.integer("AGENT_RETENTION_DAYS"))
    rows = q("""UPDATE agent_tool_calls SET result = NULL, args = '{}'::jsonb
                WHERE created_at < now() - %s AND result IS NOT NULL RETURNING id""", (age,))
    q("""UPDATE agent_runs SET checkpoint = NULL WHERE finished_at IS NOT NULL
         AND checkpoint IS NOT NULL""")
    q("DELETE FROM agent_run_steps WHERE created_at < now() - %s", (age,))
    q("DELETE FROM agent_memory_items WHERE expires_at < now() - interval '30 days'")
    return len(rows)


__all__ = ["purge", "runtime", "setup", "sweep"]
