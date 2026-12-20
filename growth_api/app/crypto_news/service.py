"""Org-scoped query & analytics service layer for Crypto News Intelligence."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..db import one, q
from . import clustering, sources


def _serialize(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize(v) for v in obj]
    return obj


def serialize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return _serialize(dict(row))


def dashboard_stats(org_id: int) -> dict[str, Any]:
    story_stats = one(
        """SELECT count(*) FILTER (WHERE status = 'active') AS total_stories,
                  count(*) FILTER (WHERE status = 'active' AND breaking) AS breaking_stories,
                  count(*) FILTER (WHERE status = 'active' AND trend_label IN ('trending', 'hot')) AS trending_stories,
                  count(*) FILTER (WHERE status = 'active' AND trend_direction = 'rising') AS rising_stories,
                  count(*) FILTER (WHERE status = 'active' AND verification_status IN ('unverified', 'needs_review', 'disputed')) AS needs_review
             FROM crypto_news_stories
            WHERE org_id = %s""",
        (org_id,),
    ) or {}
    src_stats = one(
        """SELECT count(*) AS total_sources,
                  count(*) FILTER (WHERE enabled) AS active_sources,
                  count(*) FILTER (WHERE enabled AND last_error IS NULL AND last_success_at IS NOT NULL) AS healthy_sources,
                  count(*) FILTER (WHERE enabled AND last_error IS NOT NULL) AS error_sources,
                  max(last_success_at) AS last_success_at
             FROM crypto_news_sources
            WHERE org_id = %s""",
        (org_id,),
    ) or {}
    item_stats = one(
        """SELECT count(*) AS total_articles,
                  count(*) FILTER (WHERE discovered_at >= now() - interval '24 hours') AS articles_24h
             FROM crypto_news_items
            WHERE org_id = %s""",
        (org_id,),
    ) or {}
    return _serialize({
        **story_stats,
        **src_stats,
        **item_stats,
    })


def list_stories(
    org_id: int,
    *,
    category: str = "",
    asset: str = "",
    verification_status: str = "",
    trend_label: str = "",
    status: str = "active",
    search: str = "",
    breaking_only: bool = False,
    sort: str = "trend",
    limit: int = 30,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    where = ["st.org_id = %s"]
    params: list[Any] = [org_id]

    if status in ("active", "archived"):
        where.append("st.status = %s")
        params.append(status)
    if category:
        where.append("(st.category = %s OR %s = ANY(st.categories))")
        params.extend([category, category])
    if asset:
        sym = asset.strip().upper()
        where.append("(st.primary_asset = %s OR %s = ANY(st.asset_symbols))")
        params.extend([sym, sym])
    if verification_status:
        where.append("st.verification_status = %s")
        params.append(verification_status)
    if trend_label:
        where.append("st.trend_label = %s")
        params.append(trend_label)
    if breaking_only:
        where.append("st.breaking = true")
    if search.strip():
        like = f"%{search.strip()}%"
        where.append("(st.primary_title ILIKE %s OR st.summary ILIKE %s)")
        params.extend([like, like])

    order_sql = {
        "trend": "st.trend_score DESC, st.latest_seen_at DESC, st.id DESC",
        "relevance": "st.relevance_score DESC, st.trend_score DESC, st.id DESC",
        "recent": "st.latest_seen_at DESC, st.id DESC",
        "importance": "st.importance_score DESC, st.trend_score DESC, st.id DESC",
    }.get(sort, "st.trend_score DESC, st.latest_seen_at DESC, st.id DESC")

    clause = " AND ".join(where)
    count_row = one(f"SELECT count(*) AS n FROM crypto_news_stories st WHERE {clause}", tuple(params))
    total = int(count_row["n"]) if count_row else 0

    lim = max(1, min(100, int(limit)))
    off = max(0, int(offset))
    rows = q(
        f"""SELECT st.*,
                   (SELECT COALESCE(src.publisher, src.name)
                      FROM crypto_news_story_items si
                      JOIN crypto_news_items i ON i.id = si.item_id
                      JOIN crypto_news_sources src ON src.id = i.source_id
                     WHERE si.story_id = st.id AND si.org_id = st.org_id
                     ORDER BY CASE si.publisher_relationship WHEN 'primary' THEN 0 ELSE 1 END,
                              COALESCE(i.published_at, i.discovered_at) ASC
                     LIMIT 1) AS original_publisher
              FROM crypto_news_stories st
             WHERE {clause}
             ORDER BY {order_sql}
             LIMIT %s OFFSET %s""",
        tuple([*params, lim, off]),
    )
    return [_serialize(r) for r in rows], total


def story_detail(story_id: int, org_id: int) -> dict[str, Any] | None:
    story = clustering.get_story_basic(story_id, org_id)
    if story is None:
        return None
    prov = clustering.story_provenance(story_id, org_id)
    history = story_history(story_id, org_id)
    out = _serialize(dict(story))
    out["sources"] = [_serialize(p) for p in prov]
    out["history"] = history
    return out


def story_history(story_id: int, org_id: int, *, limit: int = 48) -> list[dict[str, Any]]:
    rows = q(
        """SELECT id, captured_at, article_count, independent_source_count,
                  new_articles_since_last_snapshot, trend_score, relevance_score,
                  engagement_signals
             FROM crypto_news_snapshots
            WHERE story_id = %s AND org_id = %s
            ORDER BY captured_at ASC
            LIMIT %s""",
        (story_id, org_id, max(1, min(200, int(limit)))),
    )
    return [_serialize(r) for r in rows]


def category_counts(org_id: int) -> list[dict[str, Any]]:
    return q(
        """SELECT category, count(*)::int AS count
             FROM crypto_news_stories
            WHERE org_id = %s AND status = 'active'
            GROUP BY category
            ORDER BY count DESC, category ASC""",
        (org_id,),
    )


def asset_counts(org_id: int) -> list[dict[str, Any]]:
    return q(
        """SELECT sym AS asset, count(*)::int AS count
             FROM crypto_news_stories, unnest(asset_symbols) AS sym
            WHERE org_id = %s AND status = 'active'
            GROUP BY sym
            ORDER BY count DESC, sym ASC
            LIMIT 30""",
        (org_id,),
    )


def health_summary(org_id: int) -> dict[str, Any]:
    stats = dashboard_stats(org_id)
    srcs = sources.list_sources(org_id)
    by_health: dict[str, int] = {}
    for s in srcs:
        h = sources.source_health_status(s)
        by_health[h] = by_health.get(h, 0) + 1
    return {
        "ok": True,
        "stats": stats,
        "sources_by_health": by_health,
    }
