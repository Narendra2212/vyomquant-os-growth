"""The two recurring sweeps: connection health, and engagement collection.

HOW THIS FITS THE EXISTING QUEUE, WHICH IT DOES NOT CHANGE.

`jobs.py` has two registries and this module uses both as intended:

  * `_HANDLER_MODULES` imports this file so `@jobs.handler` populates `HANDLERS`.
  * `_SWEEPS` calls `sweep_health` and `sweep_analytics` at the start of every tick.

So a sweep is the *producer* and a handler is the *worker*, one job per row. That split is what
`publishing.sweep_due`/`publish_due` already does, for the reason the brief cares about: one
destination's failure must neither block nor retry another's. A Discord webhook that was deleted
cannot stop the Telegram channels being checked.

Nothing here schedules itself. The queue is `jobs.py`'s PostgreSQL table and the scheduler is n8n
calling `POST /jobs/run`; an in-process timer would make two things believe they own the schedule.

A SWEEP RUNS ON EVERY TICK, SO IT MUST BE CHEAP AND IDEMPOTENT.

`jobs.py` states this as a requirement of the mechanism, and a tick can be called more often than
its cron -- by a retry, or by n8n and `growth_cron.sh` both firing. Both sweeps therefore do one
bounded SELECT and enqueue with an idempotency key bucketed by the hour, so running five times in
a minute queues the same work once.

WHY HEALTH IS CHECKED ON AN INTERVAL RATHER THAN EVERY TICK.

Verifying a destination is one to three authenticated calls against the platform. Across thirty
destinations on a fifteen-minute tick that is thousands of calls a day spent to learn nothing,
and on X it would be spent against a rate limit that publishing needs. So a destination is only
due when its last check is older than `SOCIAL_HEALTH_INTERVAL_HOURS`.

WHY ANALYTICS COLLECTION BACKS OFF WITH AGE.

Engagement moves fast for a day and then barely at all. Collecting a two-year-old Reddit post
hourly is a request that cannot change an answer. Recent posts are collected hourly, the first
week daily, then weekly until `SOCIAL_ANALYTICS_HORIZON_DAYS` -- which is also what stops the
metrics table growing without bound on a long-running deployment.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from .. import jobs
from ..db import one, q
from . import PROVIDERS, collect_metrics, record_metrics, register, verify_destination

log = logging.getLogger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


def health_interval_hours() -> int:
    return _int_env("SOCIAL_HEALTH_INTERVAL_HOURS", 12)


def health_batch() -> int:
    return _int_env("SOCIAL_HEALTH_BATCH", 25)


def analytics_batch() -> int:
    return _int_env("SOCIAL_ANALYTICS_BATCH", 50)


def analytics_horizon_days() -> int:
    """Past this age a post's engagement is no longer collected at all."""
    return _int_env("SOCIAL_ANALYTICS_HORIZON_DAYS", 30)


def _hour_bucket() -> str:
    """The idempotency bucket. An hour, so a sweep repeated within a tick window queues once."""
    return datetime.now(timezone.utc).strftime("%Y%m%d%H")


# ---------------------------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------------------------

@jobs.handler("social_account_health_check")
def health_check_job(job: dict) -> dict:
    """Verify one destination and record the verdict, good or bad.

    `verify_destination` writes both the destination's status and a `social_account_health` row
    even when the verdict is bad. That is the whole value of the history: "when did this start
    failing" is unanswerable from a column that gets overwritten, and an intermittent credential
    is invisible in one.
    """
    destination_id = int((job.get("payload") or {}).get("destination_id") or 0)
    if not destination_id:
        return {"skipped": "no destination_id in the payload"}
    dest = one("SELECT id, org_id FROM social_destinations WHERE id = %s", (destination_id,))
    if dest is None:
        return {"skipped": "destination no longer exists"}
    register()
    verdict = verify_destination(destination_id, dest["org_id"])
    return {"destination": destination_id, "status": verdict.status}


def sweep_health() -> int:
    """Enqueue a health check for every destination whose last one is stale.

    `last_reviewed_at IS NULL` is included, so a newly added destination is checked on the next
    tick rather than waiting out an interval it never started.

    Only platforms whose provider can actually verify are swept. Enqueueing for a platform with
    no verifier would write an honest "this cannot be checked" verdict every interval and fill
    the health history with noise that hides the real failures.
    """
    register()
    verifiable = sorted(key for key, provider in PROVIDERS.items()
                        if provider.verify is not None)
    if not verifiable:
        return 0

    due = q("""SELECT id, org_id FROM social_destinations
                WHERE platform = ANY(%s)
                  AND status <> 'disabled'
                  AND connection_mode <> 'manual'
                  AND (last_reviewed_at IS NULL
                       OR last_reviewed_at < now() - make_interval(hours => %s))
                ORDER BY last_reviewed_at NULLS FIRST
                LIMIT %s""",
            (verifiable, health_interval_hours(), health_batch()))
    bucket = _hour_bucket()
    for dest in due:
        jobs.enqueue("social_account_health_check", {"destination_id": dest["id"]},
                     org_id=dest["org_id"],
                     idempotency_key=f"social_health:{dest['id']}:{bucket}",
                     max_attempts=2)
    return len(due)


# ---------------------------------------------------------------------------------------------
# analytics
# ---------------------------------------------------------------------------------------------

@jobs.handler("social_analytics_sync")
def analytics_sync_job(job: dict) -> dict:
    """Collect engagement for one published target and store the result, available or not.

    An unavailable result is stored rather than skipped. A row saying "X does not expose this on
    the current access tier" is the answer to "why is this column empty", and without it the
    dashboard has to choose between inventing a zero and showing nothing with no explanation.
    """
    target_id = int((job.get("payload") or {}).get("target_id") or 0)
    if not target_id:
        return {"skipped": "no target_id in the payload"}
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target_id,))
    if target is None:
        return {"skipped": "destination no longer exists"}
    if target["status"] != "published":
        # Collecting for anything else would be asking a platform about a post that is not there.
        return {"skipped": f"not published ({target['status']})"}

    register()
    result = collect_metrics(target)
    record_metrics(target, result)
    return {"target": target_id, "available": result.available,
            "collected": sorted(result.values) if result.available else [],
            "reason": "" if result.available else result.reason[:200]}


def sweep_analytics() -> int:
    """Enqueue collection for published targets whose figures are stale.

    The staleness window widens with the post's age -- hourly for the first day, daily for the
    first week, then weekly to the horizon. Those steps are chosen to match how engagement
    actually moves rather than to be adjustable for its own sake, which is why they are in the
    SQL and only the horizon and batch size are environment knobs.
    """
    register()
    collectable = sorted(key for key, provider in PROVIDERS.items()
                         if provider.metrics is not None)
    if not collectable:
        return 0

    due = q("""SELECT t.id, t.org_id
                 FROM social_platform_targets t
                 LEFT JOIN LATERAL (
                   SELECT m.collected_at FROM social_post_metrics m
                    WHERE m.target_id = t.id
                    ORDER BY m.collected_at DESC LIMIT 1
                 ) last ON true
                WHERE t.status = 'published'
                  AND t.platform = ANY(%s)
                  AND t.published_at IS NOT NULL
                  AND t.published_at > now() - make_interval(days => %s)
                  AND (last.collected_at IS NULL
                       OR last.collected_at < now() - CASE
                            WHEN t.published_at > now() - interval '1 day'  THEN interval '1 hour'
                            WHEN t.published_at > now() - interval '7 days' THEN interval '1 day'
                            ELSE interval '7 days' END)
                ORDER BY t.published_at DESC
                LIMIT %s""",
            (collectable, analytics_horizon_days(), analytics_batch()))
    bucket = _hour_bucket()
    for target in due:
        jobs.enqueue("social_analytics_sync", {"target_id": target["id"]},
                     org_id=target["org_id"],
                     idempotency_key=f"social_metrics:{target['id']}:{bucket}",
                     max_attempts=2)
    return len(due)


# ---------------------------------------------------------------------------------------------
# asynchronous publishes whose confirmation arrived late
# ---------------------------------------------------------------------------------------------

#: `provider_request_id` prefixes of platforms that publish asynchronously and record the
#: request before the platform confirms: the Postiz relay and TikTok's Content Posting API.
ASYNC_PREFIXES: tuple[str, ...] = ("postiz:", "tiktok:")


def _unconfirmed(target_id: int) -> dict | None:
    return one("""SELECT * FROM social_platform_post_data
                    WHERE target_id = %s AND provider_post_id = ''
                      AND split_part(provider_request_id, ':', 1) || ':' = ANY(%s)
                    LIMIT 1""", (target_id, list(ASYNC_PREFIXES)))


def sweep_unconfirmed() -> None:
    """Queue a re-check for each failed target whose post was handed off but not confirmed.

    Cheap and idempotent: one bounded SELECT, one job per target per 15-minute bucket. The
    re-check goes back through `publishing.publish_target`, and each provider re-checks its
    recorded request instead of sending again, so this can never post twice.
    """
    rows = q("""SELECT DISTINCT t.id, t.org_id FROM social_platform_targets t
                  JOIN social_platform_post_data p ON p.target_id = t.id
                 WHERE t.status = 'failed' AND p.provider_post_id = ''
                   AND split_part(p.provider_request_id, ':', 1) || ':' = ANY(%s)
                   AND t.updated_at > now() - interval '2 days'
                 LIMIT 50""", (list(ASYNC_PREFIXES),))
    now = datetime.now(timezone.utc)
    bucket = now.strftime("%Y%m%d%H") + str(now.minute // 15)
    for row in rows:
        jobs.enqueue("social_confirm", {"target_id": row["id"]}, org_id=row["org_id"],
                     idempotency_key=f"social-confirm:{row['id']}:{bucket}", max_attempts=1)


@jobs.handler("social_confirm")
def confirm_job(job: dict) -> dict:
    from .. import publishing
    target_id = int(job["payload"]["target_id"])
    target = one("SELECT status FROM social_platform_targets WHERE id = %s", (target_id,))
    if target is None or target["status"] != "failed" or _unconfirmed(target_id) is None:
        return {"skipped": target_id}
    publishing.release_publish_key(target_id)
    q("""UPDATE social_platform_targets SET status = 'approved', updated_at = now()
          WHERE id = %s AND status = 'failed'""", (target_id,))
    return publishing.publish_target(target_id)
