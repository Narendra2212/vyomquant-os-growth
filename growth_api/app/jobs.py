"""The durable background job queue: a PostgreSQL table, claimed with SKIP LOCKED, ticked by n8n.

Why a table and not a broker. n8n is the only scheduler in this architecture and `main.py` is
explicit about the split: "n8n schedules and triggers; this service holds the logic". The work
that needs a queue -- deadline warnings, media conversion, publishing and their retries -- needs
durability and at-most-once effects, not fan-out throughput. A table gets both and costs nothing
to operate: no Redis, no Celery, no sixth Compose service (`test_repo_state.py` asserts Compose
declares exactly five).

Three properties the design turns on:

**Claiming is one statement.** `db.q` opens, commits and closes a connection per statement, so
there is no caller-side transaction for a select-then-update claim to live in. `claim()` is a
single `UPDATE ... FROM (SELECT ... FOR UPDATE SKIP LOCKED)` so two ticks running concurrently
take disjoint sets of rows, with no race and no advisory lock.

**A handler's effect is idempotent or the job carries an idempotency key.** The queue retries,
so a handler that posts to an external platform must be safe to call twice -- either because the
call itself is keyed, or because the enqueue was. `enqueue()` returns the existing row when the
key is already present, so "ask for this work" is idempotent at the boundary.

**A dead process cannot strand a job.** A claimed row sits in 'running' with `locked_at` set. If
the process dies the row would stay there forever, so `reap()` returns rows whose lock is older
than `LEASE_MINUTES` to 'queued'. That is why a claim increments `attempts` *at claim time*
rather than on failure: a job that reliably kills its worker still exhausts its attempts instead
of being retried forever.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from .common import require_admin, require_key
from .db import one, q
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["jobs"])

#: How many jobs one tick runs. Keeps a tick's wall time bounded so n8n's HTTP request does not
#: time out and so one tick cannot monopolise the single API process.
TICK_LIMIT = int(os.getenv("JOB_TICK_LIMIT", "25"))

#: How long a claim is honoured before `reap()` considers the worker dead. Must exceed the
#: slowest handler's runtime or a long job gets re-queued while it is still running.
LEASE_MINUTES = int(os.getenv("JOB_LEASE_MINUTES", "15"))

#: Backoff cap. 2^attempts minutes reaches a day by attempt 11, which is longer than any
#: operator wants to wait for a transient failure to clear.
MAX_BACKOFF_MINUTES = int(os.getenv("JOB_MAX_BACKOFF_MINUTES", "60"))

#: Identifies which process holds a claim, for the operations page. Not a lock -- the lock is
#: the row's status -- so a duplicated value is harmless.
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

#: kind -> handler. A handler takes the job row (a dict) and returns a JSON-serialisable dict
#: recorded as the result. Raising marks the attempt failed and schedules a retry.
HANDLERS: dict[str, Callable[[dict], dict | None]] = {}

#: Job kinds that need FFmpeg, the Google Gen AI SDK, or minutes of CPU -- the work that must
#: not run on the web host. The production API instance is 2 GB and 2 vCPU shared with
#: PostgreSQL, n8n, Caddy and listmonk, so an H.264 transcode there is an outage rather than a
#: slow request.
#:
#: This is a *label*, not an enforcement. By default `tick()` still claims everything, because
#: the deployment that exists today has no separate worker and excluding these would silently
#: stop media conversion. Enforcement is opt-in per process, which is what lets the worker be
#: deployed without a flag day:
#:
#:   API container     JOB_EXCLUDE_KINDS=heavy   -> leaves this work for the worker
#:   worker container  ticks with kinds=HEAVY_KINDS
#:
#: Set the API's variable only once a worker is actually running, or the heavy queue stops.
#: Names must match the strings passed to `@handler`, which a test asserts against HANDLERS
#: rather than trusting this list to stay in step.
HEAVY_KINDS: tuple[str, ...] = (
    "video_voiceover", "video_broll", "video_render",
    "media_probe", "media_build_variant",
    # Creative production. `vizard_fetch` downloads up to a gigabyte of clips and shells out to
    # ffprobe; `creative_remux` runs FFmpeg; `obs_upload_finalise` and `adobe_asset_import` read
    # probe output the worker wrote. `vizard_submit` and `vizard_poll` are network-bound rather
    # than CPU-bound, but they belong on the same host as the fetch they hand off to -- splitting
    # one provider's chain across two images is a debugging cost with no benefit.
    #
    # The sweeps are deliberately absent. They are cheap indexed UPDATEs that must keep running
    # on a deployment with no worker, and `obs_sweep` additionally cleans the upload staging
    # directory, which belongs to whichever host accepted the chunks -- the web host.
    "vizard_submit", "vizard_poll", "vizard_fetch",
    "obs_upload_finalise", "adobe_asset_import", "creative_remux",
    # Autopilot carousels draw slides with Pillow and the DejaVu fonts, both worker-image only.
    "autopilot_carousel",
    # Content Studio carousels: the same headless-Chrome slide render, for one run's output.
    "content_output_carousel",
    # Local clip extraction: minutes of CPU transcribing, then one FFmpeg encode per clip. The
    # heaviest kind in this list by wall time, and the one that most needs to be nowhere near
    # the web host.
    "localclip_run",
)


#: Set by `worker.main`. The media worker claims heavy kinds itself, so it never defers them.
IS_WORKER = False


def _exclusions() -> tuple[str, ...]:
    """Kinds this process refuses to claim, from `JOB_EXCLUDE_KINDS`.

    `heavy` is a shorthand for HEAVY_KINDS; anything else is read as a comma-separated list of
    kind names. Empty by default, which preserves today's single-host behaviour exactly.
    """
    raw = os.getenv("JOB_EXCLUDE_KINDS", "").strip()
    if not raw:
        # Unset means automatic: a web host without FFmpeg leaves heavy work to a live media
        # worker when one is reporting in, so deploying a worker needs no change here. The
        # worker itself never defers to itself.
        if IS_WORKER:
            return ()
        try:
            from . import settings
            # A host that cannot render never claims rendering work, whether or not a worker is
            # reporting in right now. Before, this asked "is a worker alive?": during a deploy
            # the worker container is rebuilt for minutes, its heartbeat went stale, and the web
            # host claimed carousels and renders it could only fail (seen in production: "Pillow
            # is not installed here", "ffmpeg is not on PATH"). The work now waits, queued,
            # until the worker is back.
            if not settings.host_can_render():
                return HEAVY_KINDS
            return HEAVY_KINDS if settings.defer_heavy_to_worker() else ()
        except Exception:  # noqa: BLE001 - routing must never stop a tick
            return ()
    if raw.lower() == "heavy":
        return HEAVY_KINDS
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def handler(kind: str):
    """Register a job handler. Registration is by import, so the module defining a handler must
    be imported for its kind to be runnable -- `register_handlers()` below is the one place that
    import happens, and an unknown kind fails loudly rather than silently never running."""

    def wrap(fn):
        HANDLERS[kind] = fn
        return fn

    return wrap


#: Modules that register handlers with `@handler`. Imported for the side effect, by name rather
#: than by a package scan: a scan would import whatever happened to be in the directory, and the
#: failure mode of a typo here is a missing handler, which `run_one` reports loudly.
_HANDLER_MODULES = ("notify", "tasks", "media", "publishing", "video", "crmsync",
                    "creative", "obsdevice", "social.sweeps", "autopilot", "webhooks",
                    "social.inbox", "social.plugs", "crypto_news.jobs",
                    "content_orchestrator", "blog", "blogwriter", "searchconsole",
                    "agents.worker")

#: Recurring work that has no other producer: (module, function) called at the start of every
#: tick. Named rather than scanned, for the same reason as `_HANDLER_MODULES`.
#:
#: A sweep must be cheap and idempotent. It runs on every tick, and a tick can be called more
#: often than its cron -- by a retry, or by n8n and `growth_cron.sh` both running -- so a sweep
#: that queued work unconditionally would queue it repeatedly. Each one carries its own
#: idempotency key.
#:
#: `publishing.sweep_due` is here because `publish_due` had a handler and no producer, so
#: scheduled destinations were never swept and scheduling silently did nothing.
#:
#: The two social sweeps are producers for `social_account_health_check` and
#: `social_analytics_sync`. Both are interval-gated in SQL rather than running their work on
#: every tick: verifying a destination costs authenticated API calls, and on X those come out of
#: the same rate limit publishing needs.
_SWEEPS: tuple[tuple[str, str], ...] = (("publishing", "sweep_due"),
                                        ("social.sweeps", "sweep_health"),
                                        ("social.sweeps", "sweep_analytics"),
                                        ("social.sweeps", "sweep_unconfirmed"),
                                        ("autopilot", "sweep"),
                                        ("media", "sweep_unplanned"),
                                        ("social.inbox", "sweep_comments"),
                                        ("social.plugs", "sweep_plugs"),
                                        ("webhooks", "sweep_events"),
                                        ("gpumedia", "sweep_idle"),
                                        ("crypto_news.jobs", "sweep"),
                                        # Turns an artefact's own state back into its output's
                                        # state. Content Studio must not report "done" because a
                                        # job was queued, and autopilot and the video pipeline
                                        # finish on their own clock.
                                        ("content_orchestrator", "sweep"),
                                        ("blog", "sweep"),
                                        ("searchconsole", "sweep"),
                                        # Scores published posts per platform and rewrites
                                        # the playbooks the generators learn from. Throttled
                                        # inside to once an hour.
                                        ("feedback", "sweep"),
                                        ("agents.worker", "sweep"))


def run_sweeps() -> list[str]:
    """Run each sweep, returning the names that failed.

    A sweep that raises is logged and skipped rather than taking the tick down with it: the
    queue draining is more important than any one producer, and a sweep that fails this minute
    runs again in fifteen. Same containment `register_handlers` applies to a broken module.
    """
    import importlib

    failed: list[str] = []
    for module_name, func_name in _SWEEPS:
        try:
            module = importlib.import_module("." + module_name, __package__)
            getattr(module, func_name)()
        except Exception:  # noqa: BLE001
            log.exception("sweep %s.%s failed", module_name, func_name)
            failed.append(f"{module_name}.{func_name}")
    return failed


def register_handlers() -> None:
    """Import the modules that own handlers, so HANDLERS is populated before a tick.

    Called from the application lifespan and from `tick()`. Deferred rather than imported at
    module scope because those modules import this one for `@handler`, and a module-level
    import here would close the cycle.

    A module that fails to import is logged and skipped rather than taking the tick down with
    it. The consequence is contained and visible: the handlers that module owns are missing, so
    `run_one` fails those jobs with "no handler registered" and they appear on /admin/jobs.
    The alternative -- one broken module stopping every queue in the application, including the
    notification emails -- is worse, and an import error here is a deployment problem that the
    logs should name rather than a reason to stop working.
    """
    import importlib

    for name in _HANDLER_MODULES:
        try:
            importlib.import_module("." + name, __package__)
        except Exception:  # noqa: BLE001 - see docstring
            log.exception("job handler module failed to import: %s", name)


# ---------------- enqueue ----------------

def enqueue(
    kind: str,
    payload: dict | None = None,
    *,
    org_id: int = 1,
    run_after_seconds: int = 0,
    idempotency_key: str | None = None,
    max_attempts: int = 5,
) -> dict:
    """Queue one job and return its row.

    With an `idempotency_key`, a second call naming the same key returns the **existing** row
    and queues nothing. That makes "ensure this work is scheduled" safe to call from a loop, a
    retry, or two concurrent requests, which is what the publishing module will need and what
    the deadline sweep already relies on.

    `ON CONFLICT ... DO NOTHING ... RETURNING` returns no row on a conflict, so the existing row
    is fetched in a second statement. Not a race: the key is unique, so whichever caller lost
    reads the row the winner wrote.
    """
    row = one(
        """INSERT INTO jobs (org_id, kind, payload, idempotency_key, max_attempts, run_after)
           VALUES (%s, %s, %s, %s, %s, now() + make_interval(secs => %s))
           ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
           RETURNING *""",
        (org_id, kind, json.dumps(payload or {}), idempotency_key, max_attempts,
         max(0, int(run_after_seconds))),
    )
    if row is not None:
        return row
    existing = one("SELECT * FROM jobs WHERE idempotency_key = %s", (idempotency_key,))
    if existing is None:  # pragma: no cover - the key is unique and the insert conflicted
        raise RuntimeError("job insert conflicted but no row carries the key")
    return existing


# ---------------- wake-ups ----------------

class Listener:
    """Sleep until a job is queued, instead of polling the table.

    Migration 039 adds an AFTER INSERT trigger on `jobs` that runs `pg_notify('growth_jobs',
    kind)`. A worker that found nothing to do waits here on its own LISTEN connection and wakes
    the moment a job of a kind it runs is inserted. That is the back-pressure answer without a
    second service: PostgreSQL already has a pub/sub channel, and the poll it replaces drops
    from every few seconds to a slow fallback (`max_wait`), which also covers jobs scheduled for
    later (`run_after`) and retries, neither of which inserts a row.
    """

    CHANNEL = "growth_jobs"

    def __init__(self) -> None:
        self._conn = None

    def _connect(self):
        import psycopg

        from .db import DSN

        self._conn = psycopg.connect(DSN, autocommit=True)
        self._conn.execute(f"LISTEN {self.CHANNEL}")

    def close(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn = None

    def wait(self, max_wait: float, kinds: tuple[str, ...] | None = None) -> bool:
        """Block up to `max_wait` seconds (less when a queued job falls due sooner). Returns
        True when woken by a matching job."""
        timeout = max(0.5, min(max_wait, _seconds_until_due(kinds, max_wait)))
        deadline = time.monotonic() + timeout
        try:
            if self._conn is None or self._conn.closed:
                self._connect()
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                for note in self._conn.notifies(timeout=left, stop_after=1):
                    if kinds is None or note.payload in kinds:
                        return True
        except Exception:  # noqa: BLE001 - fall back to a plain sleep on a broken connection
            log.debug("job listener failed; sleeping instead", exc_info=True)
            self.close()
            time.sleep(min(timeout, 5))
            return False


def _seconds_until_due(kinds: tuple[str, ...] | None, cap: float) -> float:
    """Seconds until the earliest queued job of these kinds is due (cap when none)."""
    try:
        row = one("""SELECT EXTRACT(EPOCH FROM (min(run_after) - now())) AS s FROM jobs
                      WHERE status = 'queued' AND (%s::text[] IS NULL OR kind = ANY(%s::text[]))""",
                  (list(kinds) if kinds else None, list(kinds) if kinds else None))
        if row and row["s"] is not None:
            return max(0.0, float(row["s"]))
    except Exception:  # noqa: BLE001
        pass
    return cap


# ---------------- claim and run ----------------

def claim(limit: int = TICK_LIMIT, *, kinds: tuple[str, ...] | None = None,
          exclude_kinds: tuple[str, ...] | None = None) -> list[dict]:
    """Take up to `limit` due jobs, atomically, in one statement.

    `FOR UPDATE SKIP LOCKED` is what lets two ticks overlap safely: the second skips the rows
    the first has locked instead of blocking on them or taking them twice. The `attempts`
    increment happens here rather than on failure so that a job which crashes its worker still
    runs out of attempts -- see the module docstring.

    `kinds` and `exclude_kinds` are what let an API process and a worker process share one queue
    without fighting over it. Both filters are part of the same atomic UPDATE, so a job the
    worker should take is never briefly claimed by the web host and handed back.

    Both default to None, so the rows selected are the same ones this function has always
    selected: the production path takes no filters.

    **The returned list is ordered, and that needs a CTE rather than a bare `RETURNING`.** The
    inner `ORDER BY ... LIMIT` decides *which* rows are claimed, but `UPDATE ... RETURNING`
    makes no promise about the order it yields them in -- SQL has none to make, and PostgreSQL
    returns them in whatever order the join produced. The earlier form of this statement relied
    on that order anyway, and it held until the predicate list grew and the planner formed a
    different opinion. So the claim is wrapped in a CTE and the outer `SELECT` sorts it, which
    makes "a tick runs the oldest due work first" a property of the statement instead of an
    accident of the plan.

    It is still **one statement**, which is the load-bearing part: `db.q` commits per statement,
    so there is no transaction for a select-then-update claim to live in, and `FOR UPDATE SKIP
    LOCKED` inside the CTE is what lets two ticks take disjoint sets of rows.
    """
    predicates = ["status = 'queued'", "run_after <= now()"]
    params: list[object] = []
    if kinds:
        predicates.append("kind = ANY(%s)")
        params.append(list(kinds))
    if exclude_kinds:
        predicates.append("NOT (kind = ANY(%s))")
        params.append(list(exclude_kinds))
    params.append(max(1, int(limit)))
    params.append(WORKER_ID)
    return q(
        f"""WITH due AS (
                SELECT id FROM jobs
                 WHERE {' AND '.join(predicates)}
                 ORDER BY run_after, id
                 LIMIT %s
                 FOR UPDATE SKIP LOCKED
            ), claimed AS (
                UPDATE jobs AS j
                   SET status = 'running', locked_at = now(), locked_by = %s,
                       attempts = j.attempts + 1, updated_at = now()
                  FROM due
                 WHERE j.id = due.id
             RETURNING j.*
            )
            SELECT * FROM claimed ORDER BY run_after, id""",
        tuple(params),
    )


def _backoff_seconds(attempts: int) -> int:
    """Exponential backoff in seconds, capped. attempts is already incremented by `claim`."""
    minutes = min(2 ** max(0, attempts - 1), MAX_BACKOFF_MINUTES)
    return int(minutes * 60)


def succeed(job_id: int, result: dict | None = None) -> None:
    q("""UPDATE jobs SET status = 'done', result = %s, last_error = NULL, locked_at = NULL,
                         locked_by = NULL, updated_at = now()
         WHERE id = %s""", (json.dumps(result or {}), job_id))


def fail(job_id: int, error: str) -> str:
    """Record a failed attempt. Returns the resulting status: 'queued' or 'failed'.

    The error text is truncated and never formatted from a payload value. `safe.RedactingFilter`
    covers the log, not this column, so an exception carrying a credential would otherwise be
    readable on the operations page by any admin.
    """
    row = one("SELECT attempts, max_attempts FROM jobs WHERE id = %s", (job_id,))
    if row is None:
        return "failed"
    exhausted = row["attempts"] >= row["max_attempts"]
    if exhausted:
        q("""UPDATE jobs SET status = 'failed', last_error = %s, locked_at = NULL,
                             locked_by = NULL, updated_at = now()
             WHERE id = %s""", (error[:1000], job_id))
        return "failed"
    q("""UPDATE jobs SET status = 'queued', last_error = %s, locked_at = NULL, locked_by = NULL,
                         run_after = now() + make_interval(secs => %s), updated_at = now()
         WHERE id = %s""", (error[:1000], _backoff_seconds(row["attempts"]), job_id))
    return "queued"


def run_one(job: dict) -> str:
    """Run one claimed job. Never raises: a handler's failure is this job's problem alone.

    An unregistered kind is a failure and not a skip. A skip would leave the row 'running'
    forever and the work silently undone; a failure retries it, and after `max_attempts` lists
    it on the operations page where someone can see that a handler is missing.
    """
    fn = HANDLERS.get(job["kind"])
    if fn is None:
        return fail(job["id"], f"No handler registered for job kind {job['kind']!r}.")
    # Renew the lease while the handler runs. A 10-minute video's render, or a GPU instance
    # booting for its voiceover, outlasts LEASE_MINUTES; without this `reap()` would hand the
    # still-running job to another worker and the work would run twice.
    import threading

    done = threading.Event()

    def renew():
        while not done.wait(float(os.getenv("JOB_LEASE_RENEW_SECONDS", "60"))):
            try:
                q("UPDATE jobs SET locked_at = now() WHERE id = %s AND status = 'running'",
                  (job["id"],))
            except Exception:  # noqa: BLE001 - a missed renewal is retried next minute
                log.debug("lease renewal failed for job %s", job["id"], exc_info=True)

    renewer = threading.Thread(target=renew, name=f"lease-{job['id']}", daemon=True)
    renewer.start()
    try:
        result = fn(job)
    except Exception as exc:  # noqa: BLE001 - every handler failure lands here by design
        log.exception("job failed: id=%s kind=%s", job["id"], job["kind"])
        return fail(job["id"], f"{type(exc).__name__}: {exc}")
    finally:
        done.set()
    succeed(job["id"], result if isinstance(result, dict) else {})
    return "done"


def reap() -> int:
    """Return jobs whose worker died to the queue. Count of rows recovered.

    A row in 'running' with a stale `locked_at` is a job whose process went away; nothing else
    produces that state. Rows that have exhausted their attempts go to 'failed' instead of
    looping.
    """
    rows = q(
        """UPDATE jobs
              SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'queued' END,
                  last_error = %s,
                  locked_at = NULL, locked_by = NULL, run_after = now(), updated_at = now()
            WHERE status = 'running'
              AND locked_at < now() - make_interval(mins => %s)
        RETURNING id""",
        (f"Worker lease expired after {LEASE_MINUTES} minutes; the process holding this job "
         f"did not report back.", LEASE_MINUTES))
    return len(rows)


def tick(limit: int = TICK_LIMIT, *, kinds: tuple[str, ...] | None = None,
         exclude_kinds: tuple[str, ...] | None = None) -> dict:
    """One scheduler pass: recover stranded jobs, then run what is due.

    Reap first. A job stranded by a crash is due work, and reaping after claiming would leave it
    waiting a whole tick interval for no reason.

    With no arguments this claims every kind, as it always has. `exclude_kinds` falls back to
    `JOB_EXCLUDE_KINDS`, which is empty unless a deployment sets it, so the web host's behaviour
    does not change until someone deploys a worker and says so.
    """
    register_handlers()
    try:
        from . import settings
        settings.refresh()
    except Exception:  # noqa: BLE001 - a settings problem must not stop the queue
        log.exception("settings refresh failed")
    recovered = reap()
    # Before claiming, so work a sweep produces is eligible in this same pass rather than
    # waiting for the next one: a destination that came due is queued and published by one tick.
    sweeps_failed = run_sweeps()
    counts = {"done": 0, "queued": 0, "failed": 0}
    started = time.monotonic()
    skipped = exclude_kinds if exclude_kinds is not None else _exclusions()
    # Built conditionally, and this is not style. Passing `kinds=None, exclude_kinds=None`
    # explicitly would make `claim(limit)` -- the call this function has always made -- into a
    # three-argument call, and a test that substitutes its own `claim` to observe ordering would
    # break on the signature rather than on the behaviour. One such test exists. When no
    # filtering is asked for, nothing new is passed.
    selectors: dict[str, tuple[str, ...]] = {}
    if kinds:
        selectors["kinds"] = tuple(kinds)
    if skipped:
        selectors["exclude_kinds"] = tuple(skipped)
    for job in claim(limit, **selectors):
        counts[run_one(job)] += 1
    result = {
        "recovered": recovered,
        "ran": sum(counts.values()),
        "succeeded": counts["done"],
        "retrying": counts["queued"],
        "failed": counts["failed"],
        "seconds": round(time.monotonic() - started, 2),
    }
    # Reported only when something went wrong, so the shape every existing caller and test reads
    # is unchanged on the normal path.
    if sweeps_failed:
        result["sweeps_failed"] = sweeps_failed
    return result


# ---------------- routes ----------------

@router.post("/jobs/run", dependencies=[Depends(require_key)])
def run_jobs(limit: int = TICK_LIMIT):
    """The tick n8n calls. Guarded by the shared API key, like every other n8n-driven endpoint.

    Schedule it every 15 minutes. Deadline warnings land within one tick interval of their
    threshold, so the interval is the warning's precision -- documented in
    docs/growth-os-expansion.md rather than implied.
    """
    return tick(limit)


@router.post("/jobs/{job_id}/retry", dependencies=[Depends(require_admin)])
def retry_job(job_id: int):
    """Manual retry of a failed job, from the operations page.

    Resets `attempts` to zero: an operator retrying has usually fixed the cause, and leaving the
    count exhausted would make the row fail again on its first attempt. Only a 'failed' row is
    eligible, so this cannot duplicate work that is still running or already done.
    """
    from .auth import audit

    row = one("SELECT status, kind FROM jobs WHERE id = %s", (job_id,))
    if row is None:
        raise HTTPException(404, "No such job")
    if row["status"] != "failed":
        raise HTTPException(400, f"Only a failed job can be retried; this one is {row['status']}.")
    q("""UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(), locked_at = NULL,
                         locked_by = NULL, updated_at = now()
         WHERE id = %s AND status = 'failed'""", (job_id,))
    audit("job_retried", f"job #{job_id}", row["kind"])
    return RedirectResponse("/admin/jobs", status_code=303)


@router.post("/jobs/{job_id}/cancel", dependencies=[Depends(require_admin)])
def cancel_job(job_id: int):
    from .auth import audit

    row = one("SELECT status, kind FROM jobs WHERE id = %s", (job_id,))
    if row is None:
        raise HTTPException(404, "No such job")
    if row["status"] in ("done", "cancelled"):
        raise HTTPException(400, f"A {row['status']} job cannot be cancelled.")
    q("""UPDATE jobs SET status = 'cancelled', locked_at = NULL, locked_by = NULL,
                         updated_at = now()
         WHERE id = %s""", (job_id,))
    audit("job_cancelled", f"job #{job_id}", row["kind"])
    return RedirectResponse("/admin/jobs", status_code=303)


_STATUS_PILL = {"queued": "", "running": "warn", "done": "ok", "failed": "bad", "cancelled": ""}


@router.get("/admin/jobs", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def jobs_page(status: str = "", kind: str = ""):
    """Operations view: what is queued, what failed and why, with retry and cancel.

    Requirement 4.9 asks for job status visibility and manual retry controls. This is that
    surface, and it is shared by every module that enqueues work rather than reimplemented per
    module.
    """
    where, params = ["1=1"], []
    if status in _STATUS_PILL:
        where.append("status = %s")
        params.append(status)
    if kind:
        where.append("kind = %s")
        params.append(kind)
    rows = q(f"""SELECT id, kind, status, attempts, max_attempts, locked_by, last_error,
                        to_char(run_after, 'DD Mon HH24:MI') AS due,
                        to_char(created_at, 'DD Mon HH24:MI') AS created
                   FROM jobs WHERE {' AND '.join(where)}
                  ORDER BY id DESC LIMIT 200""", tuple(params))
    summary = {r["status"]: r["n"] for r in q("SELECT status, count(*) n FROM jobs GROUP BY status")}
    kinds = [r["kind"] for r in q("SELECT DISTINCT kind FROM jobs ORDER BY kind")]

    cards = "".join(
        f'<div class="card kpi"><div class=l>{esc(s.title())}</div>'
        f'<div class=v>{summary.get(s, 0)}</div></div>'
        for s in ("queued", "running", "done", "failed", "cancelled"))

    body_rows = "".join(
        f"<tr><td>{r['id']}</td><td>{esc(r['kind'])}</td>"
        f"<td><span class=\"pill {_STATUS_PILL.get(r['status'], '')}\">{esc(r['status'])}</span></td>"
        f"<td class=muted>{r['attempts']}/{r['max_attempts']}</td>"
        f"<td class=muted>{esc(r['due'])}</td>"
        f"<td class=muted style=\"max-width:360px;overflow-wrap:anywhere\">{esc(r['last_error'] or '')}</td>"
        f"<td>{_row_actions(r)}</td></tr>"
        for r in rows) or '<tr><td colspan=7 class=muted>No jobs yet.</td></tr>'

    kind_opts = "".join(f'<option {"selected" if k == kind else ""}>{esc(k)}</option>' for k in kinds)
    status_opts = "".join(
        f'<option value="{s}" {"selected" if s == status else ""}>{s}</option>'
        for s in ("", "queued", "running", "done", "failed", "cancelled"))

    return admin_page("Background jobs", f"""<h1>Background jobs</h1>
<p class=muted>n8n calls <code>POST /jobs/run</code> on a schedule; this page shows what it has
done. A failed job keeps its payload, so retrying it resumes the same work rather than starting
new work.</p>
<div class=grid>{cards}</div>
<form class="card row" method=get>
  <div><label>Status</label><select name=status style="width:auto">{status_opts}</select></div>
  <div><label>Kind</label><select name=kind style="width:auto"><option value="">any</option>{kind_opts}</select></div>
  <button class=ghost style="align-self:flex-end">Filter</button>
</form>
<div class=card><table><tr><th>#</th><th>Kind</th><th>Status</th><th>Tries</th><th>Due</th>
<th>Last error</th><th></th></tr>{body_rows}</table></div>""", "jobs")


def _row_actions(row: dict) -> str:
    if row["status"] == "failed":
        return (f'<form method=post action="/jobs/{row["id"]}/retry">'
                f'<button class=ghost style="padding:4px 10px">Retry</button></form>')
    if row["status"] in ("queued", "running"):
        return (f'<form method=post action="/jobs/{row["id"]}/cancel">'
                f'<button class=ghost style="padding:4px 10px">Cancel</button></form>')
    return ""
