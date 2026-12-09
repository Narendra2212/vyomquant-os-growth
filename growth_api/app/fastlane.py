"""The fast lane: run the content pipeline's light steps within seconds, not on the next tick.

WHY THIS EXISTS. The web host drains the job queue when n8n calls `POST /jobs/run`, every 15
minutes. That interval is right for deadline sweeps and analytics, and wrong for a chain of
short steps a person is waiting on: a narrated video is research -> script -> compliance on the
web host, then voiceover, footage and render on the media worker (which polls every few
seconds), then SEO and filing on the web host again. Each hand-back to the web host waited for
the next tick, so a video spent most of its time queued, not working -- up to an hour of pure
waiting -- and a "Generate now" request waited up to 15 minutes to start.

WHAT IT DOES. One daemon thread in the API process claims only the kinds below, the same way
`jobs.tick` does (`jobs.claim` is one atomic `FOR UPDATE SKIP LOCKED` statement, so this thread,
the n8n tick and the worker can never take the same row), and every 30 seconds files finished
videos (`autopilot.sweep_videos`) and plans renditions for posts waiting on them
(`media.sweep_unplanned`) instead of waiting for the tick's sweeps. Heavy kinds (FFmpeg,
Veo, variant builds) are never claimed here: they stay on the media worker.

It costs nothing when idle: one indexed UPDATE every few seconds that matches no rows.
`FASTLANE_ENABLED=false` turns it off; `FASTLANE_SECONDS` sets the idle poll (default 5).
"""
from __future__ import annotations

import logging
import os
import threading
import time

from . import jobs

log = logging.getLogger(__name__)

#: Light kinds on the path from "Generate now" (or "Approve script") to something in Review.
#: Each one is model calls or a few queries, none needs FFmpeg or Pillow -- a test asserts that
#: no kind here is in `jobs.HEAVY_KINDS` (carousel rendering is heavy, so the worker takes it).
FAST_KINDS: tuple[str, ...] = (
    "autopilot_generate", "autopilot_file_video",
    "video_research", "video_script", "video_compliance", "video_storyboard", "video_seo",
    "media_plan", "publish_attach_variants",
)

SWEEP_EVERY_SECONDS = 30

_stop = threading.Event()
_thread: threading.Thread | None = None


def enabled() -> bool:
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False  # tests drive jobs explicitly; a background claimer would race them
    return os.getenv("FASTLANE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def _interval() -> float:
    try:
        return max(1.0, float(os.getenv("FASTLANE_SECONDS", "5")))
    except ValueError:
        return 5.0


def kinds() -> tuple[str, ...]:
    """FAST_KINDS minus anything this host was told not to claim."""
    excluded = set(jobs._exclusions())
    return tuple(k for k in FAST_KINDS if k not in excluded)


def tick_once(limit: int = 2) -> int:
    """Claim and run up to `limit` due fast-lane jobs. Returns how many ran."""
    jobs.register_handlers()
    try:
        from . import settings
        settings.refresh()
    except Exception:  # noqa: BLE001 - a settings problem must not stop the queue
        log.exception("fastlane: settings refresh failed")
    wanted = kinds()
    if not wanted:
        return 0
    ran = 0
    for job in jobs.claim(limit, kinds=wanted):
        jobs.run_one(job)
        ran += 1
    return ran


def _loop() -> None:
    last_sweep = 0.0
    listener = jobs.Listener()
    while not _stop.is_set():
        ran = 0
        try:
            if time.monotonic() - last_sweep >= SWEEP_EVERY_SECONDS:
                from . import autopilot, media
                autopilot.sweep_videos()
                media.sweep_unplanned()
                last_sweep = time.monotonic()
            ran = tick_once()
        except Exception:  # noqa: BLE001 - the lane must outlive a DB blip
            log.exception("fastlane: pass failed")
        if ran:
            _stop.wait(0.2)
        else:
            # Wake on a newly queued fast-lane job (LISTEN/NOTIFY), else at the sweep interval.
            listener.wait(min(SWEEP_EVERY_SECONDS, max(_interval(), 15)), kinds())
    listener.close()


def start() -> bool:
    """Start the lane once per process. Returns whether it is running."""
    global _thread
    if not enabled():
        return False
    if _thread is not None and _thread.is_alive():
        return True
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="fastlane", daemon=True)
    _thread.start()
    log.info("fastlane: running for %s", ", ".join(FAST_KINDS))
    return True


def stop() -> None:
    _stop.set()
