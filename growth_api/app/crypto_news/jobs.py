"""Durable PostgreSQL job queue handlers and interval-gated sweep for crypto news."""
from __future__ import annotations

import logging
import time
from typing import Any

from .. import jobs
from ..db import one, q
from . import categorization, clustering, config, content_bridge, ingestion, trend_scoring, verification

log = logging.getLogger(__name__)


def _org_ids() -> list[int]:
    rows = q("SELECT id FROM organisations WHERE active = true ORDER BY id")
    return [int(r["id"]) for r in rows] or [1]


def _bucket(interval_seconds: int) -> int:
    return int(time.time() // max(60, int(interval_seconds)))


@jobs.handler("crypto_news_ingest")
def crypto_news_ingest_job(job: dict) -> dict[str, Any]:
    if not config.enabled():
        return {"skipped": "CRYPTO_NEWS_ENABLED is false"}
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or payload.get("org_id") or 1)
    force = bool(payload.get("force", False))
    res = ingestion.ingest_org(org_id, force=force)
    # Chain downstream lightweight stages when new articles arrived.
    if res.get("added", 0) > 0:
        b = _bucket(60)
        jobs.enqueue("crypto_news_cluster", {"org_id": org_id}, org_id=org_id,
                     idempotency_key=f"crypto_news:cluster:{org_id}:{b}", max_attempts=3)
    return {k: v for k, v in res.items() if k != "results"}


@jobs.handler("crypto_news_cluster")
def crypto_news_cluster_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or payload.get("org_id") or 1)
    res = clustering.cluster_unassigned(org_id, limit=int(payload.get("limit") or 200))
    if res.get("processed", 0) > 0:
        b = _bucket(60)
        jobs.enqueue("crypto_news_categorize", {"org_id": org_id}, org_id=org_id,
                     idempotency_key=f"crypto_news:categorize:{org_id}:{b}", max_attempts=3)
    return res


@jobs.handler("crypto_news_categorize")
def crypto_news_categorize_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or payload.get("org_id") or 1)
    res = categorization.categorize_stories(org_id, limit=int(payload.get("limit") or 200))
    if res.get("categorized", 0) > 0:
        b = _bucket(60)
        jobs.enqueue("crypto_news_score", {"org_id": org_id}, org_id=org_id,
                     idempotency_key=f"crypto_news:score:{org_id}:{b}", max_attempts=3)
    return res


@jobs.handler("crypto_news_score")
def crypto_news_score_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or payload.get("org_id") or 1)
    return trend_scoring.score_stories(org_id, limit=int(payload.get("limit") or 300))


@jobs.handler("crypto_news_snapshot")
def crypto_news_snapshot_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or payload.get("org_id") or 1)
    return trend_scoring.capture_snapshots(org_id, limit=int(payload.get("limit") or 300))


@jobs.handler("crypto_news_verify")
def crypto_news_verify_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or payload.get("org_id") or 1)
    return verification.verify_stories_batch(org_id, limit=int(payload.get("limit") or 200))


def _load_user(user_id: int, org_id: int) -> dict[str, Any] | None:
    return one("SELECT id, email, name, role, org_id FROM users WHERE id = %s AND org_id = %s",
               (user_id, org_id))


@jobs.handler("crypto_news_create_content")
def crypto_news_create_content_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or 1)
    story_id = int(payload.get("story_id") or 0)
    user_id = int(payload.get("user_id") or 0)
    user = _load_user(user_id, org_id)
    if not story_id or user is None:
        return {"skipped": "missing story_id or user"}
    return content_bridge.create_content_from_story(
        story_id,
        org_id,
        user=user,
        fmt=str(payload.get("format") or "text"),
        angle=str(payload.get("angle") or "educational"),
        destination_ids=list(payload.get("destination_ids") or []),
        channels=list(payload.get("channels") or []),
    )


@jobs.handler("crypto_news_create_video")
def crypto_news_create_video_job(job: dict) -> dict[str, Any]:
    payload = job.get("payload") or {}
    org_id = int(job.get("org_id") or 1)
    story_id = int(payload.get("story_id") or 0)
    user_id = int(payload.get("user_id") or 0)
    user = _load_user(user_id, org_id)
    if not story_id or user is None:
        return {"skipped": "missing story_id or user"}
    return content_bridge.create_video_from_story(
        story_id,
        org_id,
        user=user,
        pillar=str(payload.get("pillar") or "educational"),
        length=str(payload.get("length") or ""),
        approve_script=bool(payload.get("approve_script", True)),
        voice=str(payload.get("voice") or ""),
        theme=str(payload.get("theme") or ""),
        ai_style=str(payload.get("ai_style") or ""),
    )


def run_pipeline_sync(org_id: int, *, force: bool = False) -> dict[str, Any]:
    """Run full deterministic pipeline synchronously (used by manual triggers & /crypto-news/ingest)."""
    ing = ingestion.ingest_org(org_id, force=force)
    clu = clustering.cluster_unassigned(org_id)
    cat = categorization.categorize_stories(org_id)
    sco = trend_scoring.score_stories(org_id)
    ver = verification.verify_stories_batch(org_id)
    return {
        "org_id": org_id,
        "ingestion": {k: v for k, v in ing.items() if k != "results"},
        "clustering": clu,
        "categorization": cat,
        "scoring": sco,
        "verification": ver,
    }


def sweep() -> int:
    """Interval-gated producer called from ``jobs.tick()``. Cheap and idempotent."""
    if not config.enabled():
        return 0
    enqueued = 0
    ingest_b = _bucket(config.ingest_interval_seconds())
    score_b = _bucket(config.scoring_interval_seconds())
    snap_b = _bucket(config.snapshot_interval_seconds())

    for org_id in _org_ids():
        # Only schedule orgs that actually have enabled crypto news sources.
        has_src = one(
            "SELECT 1 FROM crypto_news_sources WHERE org_id = %s AND enabled = true LIMIT 1",
            (org_id,),
        )
        if not has_src:
            continue
        jobs.enqueue(
            "crypto_news_ingest",
            {"org_id": org_id},
            org_id=org_id,
            idempotency_key=f"crypto_news:ingest:{org_id}:{ingest_b}",
            max_attempts=3,
        )
        jobs.enqueue(
            "crypto_news_cluster",
            {"org_id": org_id},
            org_id=org_id,
            idempotency_key=f"crypto_news:sweep_cluster:{org_id}:{ingest_b}",
            max_attempts=3,
        )
        jobs.enqueue(
            "crypto_news_categorize",
            {"org_id": org_id},
            org_id=org_id,
            idempotency_key=f"crypto_news:sweep_cat:{org_id}:{ingest_b}",
            max_attempts=3,
        )
        jobs.enqueue(
            "crypto_news_score",
            {"org_id": org_id},
            org_id=org_id,
            idempotency_key=f"crypto_news:sweep_score:{org_id}:{score_b}",
            max_attempts=3,
        )
        jobs.enqueue(
            "crypto_news_verify",
            {"org_id": org_id},
            org_id=org_id,
            idempotency_key=f"crypto_news:sweep_verify:{org_id}:{score_b}",
            max_attempts=3,
        )
        jobs.enqueue(
            "crypto_news_snapshot",
            {"org_id": org_id},
            org_id=org_id,
            idempotency_key=f"crypto_news:sweep_snap:{org_id}:{snap_b}",
            max_attempts=3,
        )
        enqueued += 6
    return enqueued
