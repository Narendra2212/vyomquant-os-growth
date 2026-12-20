"""Trend scoring engine with exponential time decay, coverage velocity, and historical snapshots.

All component scores are normalized to ``0..100``. If engagement signals are unavailable, remaining
weights are dynamically renormalized instead of fabricating engagement data.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..db import one, q
from . import config
from .utils import ensure_utc, utcnow

_EVENT_IMPORTANCE: dict[str, float] = {
    "hack_exploit": 90.0,
    "regulatory_action": 82.0,
    "etf_flow": 78.0,
    "exchange_event": 76.0,
    "macro_event": 74.0,
    "market_move": 70.0,
    "protocol_upgrade": 65.0,
    "partnership": 55.0,
    "news": 42.0,
}

_HIGH_IMPACT_KEYWORDS: tuple[str, ...] = (
    "sec", "etf", "hack", "exploit", "outage", "halts", "ban", "sanctions",
    "depeg", "bankruptcy", "insolvency", "liquidation", "all-time high", "rate cut",
    "rate hike", "fomc", "cpi", "fiu", "rbi", "sebi", "billion", "blackrock",
    "binance", "coinbase", "tether", "federal reserve",
)

_PRIORITY_CATEGORIES = frozenset({
    "Regulation and Policy",
    "Security and Hacks",
    "Exploits and Scams",
    "ETFs",
    "Exchanges",
    "Stablecoins",
    "Institutional Adoption",
    "Macro Economics",
    "Bitcoin",
    "Ethereum",
})


@dataclass(slots=True)
class TrendResult:
    trend_score: float
    importance_score: float
    trend_label: str
    trend_direction: str
    breaking: bool
    components: dict[str, Any]


def recency_score(latest_seen_at: datetime | None, *, now: datetime | None = None,
                  half_life_hours: float = 12.0) -> float:
    """Continuous exponential time decay mapped to 0..100 (no step-function bonuses)."""
    ref = ensure_utc(now) or utcnow()
    seen = ensure_utc(latest_seen_at) or ref
    age_hours = max(0.0, (ref - seen).total_seconds() / 3600.0)
    score = 100.0 * math.exp(-math.log(2.0) * (age_hours / max(0.5, half_life_hours)))
    return round(max(0.0, min(100.0, score)), 2)


def independent_source_score(independent_source_count: int) -> float:
    """Diminishing-returns curve over distinct independent publishers (0..100)."""
    n = max(0, int(independent_source_count))
    if n == 0:
        return 0.0
    # 1 -> 20, 2 -> 46, 3 -> 65, 4 -> 78, 5 -> 86, 6 -> 92, 8+ -> ~98-100
    score = 100.0 * (1.0 - math.exp(-0.48 * n))
    if n == 1:
        score = min(score, 22.0)
    return round(max(0.0, min(100.0, score)), 2)


def importance_score(story: dict[str, Any]) -> float:
    """Estimate story importance (0..100) from event type, category, and impact signals."""
    base = _EVENT_IMPORTANCE.get(str(story.get("event_type") or "news"), 42.0)
    cats = set(story.get("categories") or [])
    if story.get("category"):
        cats.add(story["category"])
    cat_bonus = 8.0 if (cats & _PRIORITY_CATEGORIES) else 0.0

    text = f"{story.get('primary_title') or ''} {story.get('summary') or ''}".lower()
    kw_hits = sum(1 for kw in _HIGH_IMPACT_KEYWORDS if kw in text)
    kw_bonus = min(18.0, kw_hits * 4.5)

    # Slight bump for major core assets (BTC/ETH/SOL) moving markets.
    assets = set(story.get("asset_symbols") or [])
    asset_bonus = 4.0 if (assets & {"BTC", "ETH"}) else (2.0 if "SOL" in assets else 0.0)

    # Reduce hype-only single-source clickbait slightly.
    if int(story.get("independent_source_count") or 1) >= 2:
        corrob_bonus = 4.0
    else:
        corrob_bonus = 0.0

    raw = base * 0.72 + cat_bonus + kw_bonus + asset_bonus + corrob_bonus
    return round(max(0.0, min(100.0, raw)), 2)


def velocity_score(
    *,
    independent_source_count: int,
    first_seen_at: datetime | None,
    latest_seen_at: datetime | None,
    prev_snapshot: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> float:
    """Measure rate of new independent coverage (0..100)."""
    ref = ensure_utc(now) or utcnow()
    first = ensure_utc(first_seen_at) or ref
    latest = ensure_utc(latest_seen_at) or first
    age_hours = max(0.5, (ref - first).total_seconds() / 3600.0)
    indep = max(1, int(independent_source_count))

    # Baseline spread rate: independent sources per hour, softened for single-source stories.
    if indep == 1:
        # A brand-new single article has moderate initial momentum that decays quickly.
        spread_rate = 0.35 / max(1.0, age_hours ** 0.7)
    else:
        span_hours = max(0.5, (latest - first).total_seconds() / 3600.0)
        spread_rate = indep / max(1.0, min(age_hours, span_hours + 1.0))

    base_score = 100.0 * (1.0 - math.exp(-0.9 * spread_rate))

    if prev_snapshot:
        prev_indep = int(prev_snapshot.get("independent_source_count") or 0)
        prev_time = ensure_utc(prev_snapshot.get("captured_at"))
        delta_indep = max(0, indep - prev_indep)
        if prev_time:
            elapsed_h = max(0.25, (ref - prev_time).total_seconds() / 3600.0)
            snap_rate = delta_indep / elapsed_h
            snap_score = 100.0 * (1.0 - math.exp(-1.1 * snap_rate))
            # Combine snapshot acceleration with overall spread rate.
            if delta_indep > 0:
                score = max(base_score, 0.45 * base_score + 0.55 * snap_score)
            else:
                # No new independent sources since last snapshot -> cool velocity down.
                score = base_score * 0.60
            return round(max(0.0, min(100.0, score)), 2)

    return round(max(0.0, min(100.0, base_score)), 2)


def reliability_score(avg_reliability: float | None, *, has_primary_source: bool = False) -> float:
    """Convert publisher reliability weight (0..1) into 0..100."""
    base = float(avg_reliability if avg_reliability is not None else 0.70) * 100.0
    if has_primary_source:
        base = min(100.0, base + 6.0)
    return round(max(0.0, min(100.0, base)), 2)


def classify_lifecycle(
    *,
    trend_score: float,
    importance: float,
    recency: float,
    velocity: float,
    independent_sources: int,
    article_count: int,
    age_hours: float,
    trend_direction: str,
    has_primary_or_tier1: bool,
) -> tuple[str, bool]:
    """Classify story into breaking | trending | hot | rising | developing | normal.

    A story is NEVER labeled breaking solely because it was recently published.
    """
    is_breaking = (
        age_hours <= 4.0
        and importance >= 68.0
        and (
            independent_sources >= 2
            or (has_primary_or_tier1 and importance >= 80.0)
        )
    )
    if is_breaking:
        return "breaking", True
    if trend_score >= 70.0 and (independent_sources >= 2 or velocity >= 60.0):
        return "trending", False
    if trend_score >= 58.0 and recency >= 60.0:
        return "hot", False
    if trend_direction == "rising" and velocity >= 42.0 and trend_score >= 38.0:
        return "rising", False
    if age_hours <= 36.0 and article_count >= 2 and trend_score >= 35.0:
        return "developing", False
    return "normal", False


def compute_trend(
    story: dict[str, Any],
    *,
    avg_reliability: float | None = None,
    has_primary_source: bool = False,
    has_tier1_source: bool = False,
    prev_snapshot: dict[str, Any] | None = None,
    engagement_score: float | None = None,
    weights: dict[str, float] | None = None,
    now: datetime | None = None,
) -> TrendResult:
    """Compute composite 0..100 trend score and lifecycle classification."""
    ref = ensure_utc(now) or utcnow()
    w = dict(weights or config.trend_weights())
    indep = int(story.get("independent_source_count") or 1)
    article_count = int(story.get("article_count") or indep)
    first_seen = ensure_utc(story.get("first_seen_at")) or ref
    latest_seen = ensure_utc(story.get("latest_seen_at")) or first_seen
    age_hours = max(0.0, (ref - first_seen).total_seconds() / 3600.0)

    c_recency = recency_score(latest_seen, now=ref)
    c_velocity = velocity_score(
        independent_source_count=indep,
        first_seen_at=first_seen,
        latest_seen_at=latest_seen,
        prev_snapshot=prev_snapshot,
        now=ref,
    )
    c_sources = independent_source_score(indep)
    c_importance = importance_score(story)
    c_reliability = reliability_score(avg_reliability, has_primary_source=has_primary_source)

    available: dict[str, float] = {
        "recency": c_recency,
        "velocity": c_velocity,
        "sources": c_sources,
        "importance": c_importance,
        "reliability": c_reliability,
    }
    if engagement_score is not None:
        available["engagement"] = round(max(0.0, min(100.0, float(engagement_score))), 2)

    # Dynamically renormalize weights over available components (never fabricate engagement).
    total_w = sum(max(0.0, float(w.get(k, 0.0))) for k in available)
    if total_w <= 0:
        norm_w = {k: 1.0 / len(available) for k in available}
    else:
        norm_w = {k: max(0.0, float(w.get(k, 0.0))) / total_w for k in available}

    score = sum(available[k] * norm_w[k] for k in available)
    score = round(max(0.0, min(100.0, score)), 2)

    if prev_snapshot and prev_snapshot.get("trend_score") is not None:
        prev_score = float(prev_snapshot["trend_score"])
        delta = score - prev_score
        if delta >= 3.0:
            direction = "rising"
        elif delta <= -3.0:
            direction = "declining"
        else:
            direction = "stable"
    elif indep >= 2 and c_velocity >= 52.0:
        direction = "rising"
    elif age_hours >= 24.0:
        direction = "declining"
    else:
        direction = "stable"

    label, is_breaking = classify_lifecycle(
        trend_score=score,
        importance=c_importance,
        recency=c_recency,
        velocity=c_velocity,
        independent_sources=indep,
        article_count=article_count,
        age_hours=age_hours,
        trend_direction=direction,
        has_primary_or_tier1=(has_primary_source or has_tier1_source),
    )

    components: dict[str, Any] = {
        "recency": c_recency,
        "velocity": c_velocity,
        "sources": c_sources,
        "importance": c_importance,
        "reliability": c_reliability,
        "engagement": available.get("engagement"),
        "weights_applied": {k: round(v, 4) for k, v in norm_w.items()},
    }
    return TrendResult(
        trend_score=score,
        importance_score=c_importance,
        trend_label=label,
        trend_direction=direction,
        breaking=is_breaking,
        components=components,
    )


def score_stories(org_id: int, *, limit: int = 300) -> dict[str, Any]:
    """Recalculate trend AND relevance scores for active stories in ``org_id``."""
    from . import relevance_scoring

    stories = q(
        """SELECT * FROM crypto_news_stories
            WHERE org_id = %s AND status = 'active'
            ORDER BY latest_seen_at DESC
            LIMIT %s""",
        (org_id, max(1, int(limit))),
    )
    updated = 0
    for story in stories:
        stats = one(
            """SELECT AVG(s.reliability_weight) AS avg_rel,
                      BOOL_OR(s.is_primary_source) AS has_primary,
                      BOOL_OR(s.tier = 1) AS has_tier1
                 FROM (
                   SELECT DISTINCT ON (lower(COALESCE(src.publisher, src.name)))
                          src.reliability_weight, src.is_primary_source, src.tier
                     FROM crypto_news_story_items si
                     JOIN crypto_news_items i ON i.id = si.item_id
                     JOIN crypto_news_sources src ON src.id = i.source_id
                    WHERE si.story_id = %s AND si.org_id = %s
                      AND si.publisher_relationship IN ('primary', 'independent')
                 ) s""",
            (story["id"], org_id),
        ) or {}
        prev = one(
            """SELECT captured_at, article_count, independent_source_count, trend_score
                 FROM crypto_news_snapshots
                WHERE story_id = %s AND org_id = %s
                ORDER BY captured_at DESC LIMIT 1""",
            (story["id"], org_id),
        )
        t_res = compute_trend(
            story,
            avg_reliability=float(stats["avg_rel"]) if stats.get("avg_rel") is not None else 0.70,
            has_primary_source=bool(stats.get("has_primary")),
            has_tier1_source=bool(stats.get("has_tier1")),
            prev_snapshot=prev,
        )
        r_res = relevance_scoring.compute_relevance(story, importance=t_res.importance_score)
        q(
            """UPDATE crypto_news_stories
                  SET trend_score = %s,
                      trend_label = %s,
                      trend_direction = %s,
                      trend_components = %s::jsonb,
                      importance_score = %s,
                      breaking = %s,
                      relevance_score = %s,
                      relevance_components = %s::jsonb,
                      updated_at = now()
                WHERE id = %s AND org_id = %s""",
            (
                t_res.trend_score,
                t_res.trend_label,
                t_res.trend_direction,
                json.dumps(t_res.components),
                t_res.importance_score,
                t_res.breaking,
                r_res.relevance_score,
                json.dumps(r_res.components),
                story["id"],
                org_id,
            ),
        )
        updated += 1
    return {"org_id": org_id, "scored": updated}


def capture_snapshots(org_id: int, *, limit: int = 300) -> dict[str, Any]:
    """Store periodic historical snapshots for active stories to power velocity & charts."""
    stories = q(
        """SELECT id, article_count, independent_source_count, trend_score, relevance_score
             FROM crypto_news_stories
            WHERE org_id = %s AND status = 'active'
              AND latest_seen_at >= now() - interval '7 days'
            ORDER BY trend_score DESC, latest_seen_at DESC
            LIMIT %s""",
        (org_id, max(1, int(limit))),
    )
    created = 0
    for s in stories:
        prev = one(
            """SELECT article_count FROM crypto_news_snapshots
                WHERE story_id = %s AND org_id = %s
                ORDER BY captured_at DESC LIMIT 1""",
            (s["id"], org_id),
        )
        prev_count = int(prev["article_count"]) if prev else 0
        delta = max(0, int(s["article_count"] or 0) - prev_count)
        q(
            """INSERT INTO crypto_news_snapshots
                 (org_id, story_id, article_count, independent_source_count,
                  new_articles_since_last_snapshot, trend_score, relevance_score,
                  engagement_signals)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'{}'::jsonb)""",
            (
                org_id, s["id"], int(s["article_count"] or 0),
                int(s["independent_source_count"] or 0), delta,
                float(s["trend_score"] or 0.0), float(s["relevance_score"] or 0.0),
            ),
        )
        created += 1
    return {"org_id": org_id, "snapshots": created}
