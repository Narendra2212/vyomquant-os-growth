"""The media worker's entry point: tick the existing job queue, forever, for the heavy kinds.

Run as `python -m app.worker` inside the worker image, where `COPY app ./app` makes `app` the
package -- the same layout `uvicorn app.main:app` uses in the web image. From a repository
checkout it is `python -m growth_api.app.worker`.

WHY A LOOP AND NOT A SECOND SCHEDULER. n8n is the only scheduler in this architecture and
`main.py` is explicit about the split: "n8n schedules and triggers; this service holds the
logic". That holds here. This process schedules nothing -- it claims work that is already due in
the `jobs` table and runs it. What it adds is a *place* for work the web host must not do, not a
new source of work.

So there is no Redis, no Celery and no second queue. `jobs.claim` is one atomic UPDATE with
`FOR UPDATE SKIP LOCKED`, which already makes concurrent tickers safe: this loop and the web
host's `POST /jobs/run` can run at the same time and take disjoint sets of rows. The only thing
needed to keep them off each other's work is the kind filter, and that is an argument to
`tick()`.

THE DIVISION OF LABOUR, AND THE ORDER TO DEPLOY IT IN.

    worker (this process)   ticks kinds=jobs.HEAVY_KINDS
    growth-api              set JOB_EXCLUDE_KINDS=heavy, *after* this worker is running

The order matters and the wrong order is a silent outage. `JOB_EXCLUDE_KINDS` is empty by
default, so until someone sets it the web host keeps claiming everything -- which is correct for
the deployment that exists today and has no worker. Setting it before a worker exists leaves
media conversion, rendering and Veo generation queued with nothing to run them, and the only
symptom is work that never finishes.

WHAT THIS HOST NEEDS THAT THE WEB HOST DOES NOT. FFmpeg and ffprobe, `edge-tts`, `boto3` and
`google-genai` -- `growth_api/requirements-worker.txt` and `Dockerfile.worker`. It does not need
to serve HTTP and does not open a port: it reaches PostgreSQL and S3 outbound and nothing reaches
it. One less listening socket is one less thing to secure.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time

from . import jobs, safe

log = logging.getLogger("growth.worker")

#: Longest an idle worker waits before looking at the queue again. It normally wakes much sooner:
#: a new job wakes it through LISTEN/NOTIFY (`jobs.Listener`), and a job scheduled for later
#: shortens the wait to its due time. So this is a safety net, not a polling interval.
IDLE_SLEEP = int(os.getenv("WORKER_IDLE_SECONDS", "60"))

#: Seconds between ticks when the previous tick did work. Short, because a Veo poll chain
#: advances one step per tick and the campaign's wall time is the sum of those steps.
BUSY_SLEEP = int(os.getenv("WORKER_BUSY_SECONDS", "2"))

#: Jobs one tick may run. Lower than the API's default: a render is minutes, so a large batch
#: would delay the reaper and the Veo polls behind it.
TICK_LIMIT = int(os.getenv("WORKER_TICK_LIMIT", "4"))

#: Seconds between heartbeats written to `worker_heartbeats`.
HEARTBEAT_SECONDS = 60

#: Which kinds this process claims. Defaults to the heavy set; `WORKER_KINDS=all` makes this a
#: general worker, which is what a single-host deployment wants if it ever runs this at all.
def _kinds() -> tuple[str, ...] | None:
    raw = os.getenv("WORKER_KINDS", "heavy").strip().lower()
    if raw == "all":
        return None
    if raw == "heavy":
        return jobs.HEAVY_KINDS
    return tuple(part.strip() for part in raw.split(",") if part.strip())


_stop = False


def _handle_signal(signum, _frame):
    """Stop after the current tick rather than mid-job.

    A render killed halfway leaves a temporary directory and a job in `running` that `reap()`
    has to recover a lease later; finishing the tick costs a few seconds of shutdown and leaves
    the queue consistent. Docker sends SIGTERM and waits ten seconds by default, which one tick
    of four jobs can exceed -- so `stop_grace_period` is raised in the compose file rather than
    this loop pretending it can always finish.
    """
    global _stop
    _stop = True
    log.info("worker: signal %s received, finishing the current tick", signum)


def _start_heartbeat_thread(kinds_label: str) -> None:
    """Keep reporting in while a long job runs.

    The loop below only beats between jobs, so a 20-minute render made a busy worker look
    offline after WORKER_STALE_SECONDS: the setup page said "worker offline" and, before
    `jobs._exclusions` stopped it, the web host picked up heavy jobs it could only fail. The
    capabilities are computed once here; the loop's own beat keeps refreshing them.
    """
    import threading

    from . import settings

    try:
        caps = settings.worker_capabilities()
    except Exception:  # noqa: BLE001
        caps = {}

    def beat_forever() -> None:
        while not _stop:
            time.sleep(HEARTBEAT_SECONDS)
            try:
                settings.beat(jobs.WORKER_ID, kinds_label, caps)
            except Exception:  # noqa: BLE001 - a missed beat is logged, never fatal
                log.warning("worker: background heartbeat failed", exc_info=True)

    threading.Thread(target=beat_forever, name="heartbeat", daemon=True).start()


def main() -> int:
    logging.basicConfig(
        level=os.getenv("WORKER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # The same redaction the API installs. A worker handles provider errors and storage keys,
    # so it is at least as likely to log something that must not be readable.
    logging.getLogger().addFilter(safe.RedactingFilter())

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    kinds = _kinds()
    jobs.IS_WORKER = True
    jobs.register_handlers()
    # Settings entered on /admin/pipeline/setup (API keys, Veo project, voice) before anything
    # reads them. `jobs.tick` re-checks every tick, so later changes arrive without a restart.
    from . import settings
    try:
        settings.refresh(force=True)
    except Exception:  # noqa: BLE001
        log.exception("worker: could not load settings")
    log.info("worker %s starting; kinds=%s limit=%s", jobs.WORKER_ID,
             ",".join(kinds) if kinds else "all", TICK_LIMIT)

    # Reported once at startup so the logs say what this host can actually do. A worker whose
    # image is missing FFmpeg looks identical to a healthy one until a render fails.
    from . import video

    for name, (ok, why) in video.capabilities().items():
        log.info("capability %-12s %-13s %s", name, "ok" if ok else "MISSING", why)

    last_beat = 0.0
    listener = jobs.Listener()
    kinds_label = ",".join(kinds) if kinds else "all"
    _start_heartbeat_thread(kinds_label)
    while not _stop:
        # Heartbeat with capabilities, so the setup page can say "video engine online" and the
        # web host routes rendering here. Once a minute, recomputed so a fixed key shows up.
        if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
            try:
                settings.beat(jobs.WORKER_ID, kinds_label, settings.worker_capabilities())
                last_beat = time.monotonic()
            except Exception:  # noqa: BLE001
                log.exception("worker: heartbeat failed")
        try:
            result = jobs.tick(TICK_LIMIT, kinds=kinds)
        except Exception:  # noqa: BLE001 - a worker that exits on a transient error is worse
            # A database blip must not end the process: the container would restart, which is
            # fine, but a crash loop also loses the capability report above and makes the real
            # cause harder to find than one logged exception per tick.
            log.exception("worker: tick failed")
            time.sleep(IDLE_SLEEP)
            continue
        if result["ran"] or result["recovered"]:
            log.info("tick %s", result)
            time.sleep(BUSY_SLEEP)
        else:
            # Woken by a queued job of a kind this worker runs, or by the next due time.
            listener.wait(min(IDLE_SLEEP, HEARTBEAT_SECONDS), kinds)

    listener.close()
    log.info("worker %s stopped", jobs.WORKER_ID)
    return 0


if __name__ == "__main__":
    sys.exit(main())
