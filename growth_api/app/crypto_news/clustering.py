"""Story clustering: group articles about the same event while preserving source provenance."""
from __future__ import annotations

from typing import Any

from ..db import one, q, tq, tone, tx
from . import config, deduplication
from .utils import ensure_utc, utcnow


def _recompute_story_counts(c, story_id: int) -> dict[str, Any]:
    """Recompute article_count, independent_source_count, first_seen_at, latest_seen_at."""
    rows = tq(
        c,
        """SELECT si.publisher_relationship, i.published_at, i.discovered_at,
                  COALESCE(s.publisher, s.name) AS publisher
             FROM crypto_news_story_items si
             JOIN crypto_news_items i ON i.id = si.item_id
             JOIN crypto_news_sources s ON s.id = i.source_id
            WHERE si.story_id = %s
            ORDER BY COALESCE(i.published_at, i.discovered_at) ASC, i.id ASC""",
        (story_id,),
    )
    if not rows:
        return {"article_count": 0, "independent_source_count": 0}

    article_count = len(rows)
    independent_pubs = {
        (r["publisher"] or "").strip().lower()
        for r in rows
        if r["publisher_relationship"] in ("primary", "independent") and (r["publisher"] or "").strip()
    }
    independent_count = max(1, len(independent_pubs)) if rows else 0

    times = [ensure_utc(r["published_at"] or r["discovered_at"]) for r in rows]
    valid_times = [t for t in times if t is not None]
    first_seen = min(valid_times) if valid_times else utcnow()
    latest_seen = max(valid_times) if valid_times else first_seen

    tone(
        c,
        """UPDATE crypto_news_stories
              SET article_count = %s,
                  independent_source_count = %s,
                  first_seen_at = %s,
                  latest_seen_at = %s,
                  updated_at = now()
            WHERE id = %s""",
        (article_count, independent_count, first_seen, latest_seen, story_id),
    )
    return {
        "article_count": article_count,
        "independent_source_count": independent_count,
        "first_seen_at": first_seen,
        "latest_seen_at": latest_seen,
    }


def _candidate_stories(org_id: int, window_hours: int) -> list[dict[str, Any]]:
    stories = q(
        """SELECT id, org_id, primary_title, summary, first_seen_at, latest_seen_at,
                  article_count, independent_source_count, asset_symbols, category
             FROM crypto_news_stories
            WHERE org_id = %s AND status = 'active'
              AND latest_seen_at >= now() - make_interval(hours => %s)
            ORDER BY latest_seen_at DESC
            LIMIT 300""",
        (org_id, max(1, int(window_hours) + 12)),
    )
    if not stories:
        return []
    story_ids = [s["id"] for s in stories]
    links = q(
        """SELECT si.story_id, i.id AS item_id, i.title, i.description, i.canonical_url,
                  i.normalized_title, i.published_at, i.discovered_at, i.metadata,
                  COALESCE(src.publisher, src.name) AS publisher
             FROM crypto_news_story_items si
             JOIN crypto_news_items i ON i.id = si.item_id
             JOIN crypto_news_sources src ON src.id = i.source_id
            WHERE si.story_id = ANY(%s)""",
        (story_ids,),
    )
    by_story: dict[int, list[dict[str, Any]]] = {s["id"]: [] for s in stories}
    for link in links:
        by_story.setdefault(link["story_id"], []).append(link)
    for s in stories:
        s["_items"] = by_story.get(s["id"], [])
    return stories


def cluster_unassigned(org_id: int, *, limit: int = 200) -> dict[str, Any]:
    """Attach unclustered items for ``org_id`` to matching stories or create new stories."""
    window_hours = config.cluster_window_hours()
    items = q(
        """SELECT i.*, COALESCE(s.publisher, s.name) AS publisher, s.reliability_weight
             FROM crypto_news_items i
             JOIN crypto_news_sources s ON s.id = i.source_id
            WHERE i.org_id = %s
              AND NOT EXISTS (
                  SELECT 1 FROM crypto_news_story_items si WHERE si.item_id = i.id
              )
            ORDER BY COALESCE(i.published_at, i.discovered_at) ASC, i.id ASC
            LIMIT %s""",
        (org_id, max(1, int(limit))),
    )
    if not items:
        return {"org_id": org_id, "processed": 0, "new_stories": 0, "merged": 0, "syndicated": 0}

    candidates = _candidate_stories(org_id, window_hours)
    new_stories = 0
    merged = 0
    syndicated = 0

    for item in items:
        best_story: dict[str, Any] | None = None
        best_match: deduplication.MatchResult | None = None
        for story in candidates:
            m = deduplication.match_item_to_story(
                item, story, story.get("_items", []), window_hours=window_hours
            )
            if m.is_match and (best_match is None or m.similarity > best_match.similarity):
                best_story = story
                best_match = m

        with tx() as c:
            if best_story is None or best_match is None:
                seen = ensure_utc(item.get("published_at") or item.get("discovered_at")) or utcnow()
                story_row = tone(
                    c,
                    """INSERT INTO crypto_news_stories
                         (org_id, primary_title, summary, first_seen_at, latest_seen_at,
                          article_count, independent_source_count, status, verification_status)
                       VALUES (%s, %s, %s, %s, %s, 1, 1, 'active', 'unverified')
                       RETURNING *""",
                    (org_id, item["title"], item.get("description") or "", seen, seen),
                )
                tq(
                    c,
                    """INSERT INTO crypto_news_story_items
                         (org_id, story_id, item_id, publisher_relationship, similarity_score)
                       VALUES (%s, %s, %s, 'primary', 1.000)
                       ON CONFLICT (item_id) DO NOTHING""",
                    (org_id, story_row["id"], item["id"]),
                )
                story_row["_items"] = [item]
                candidates.insert(0, story_row)
                new_stories += 1
            else:
                rel = best_match.relationship
                tq(
                    c,
                    """INSERT INTO crypto_news_story_items
                         (org_id, story_id, item_id, publisher_relationship, similarity_score)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (item_id) DO NOTHING""",
                    (org_id, best_story["id"], item["id"], rel, best_match.similarity),
                )
                # Update story summary if previous was empty and new excerpt is richer.
                if (not best_story.get("summary") and item.get("description")):
                    tq(
                        c,
                        "UPDATE crypto_news_stories SET summary = %s, updated_at = now() WHERE id = %s",
                        (item["description"], best_story["id"]),
                    )
                    best_story["summary"] = item["description"]
                counts = _recompute_story_counts(c, best_story["id"])
                best_story.update(counts)
                best_story.setdefault("_items", []).append(item)
                merged += 1
                if rel == "syndicated":
                    syndicated += 1

    return {
        "org_id": org_id,
        "processed": len(items),
        "new_stories": new_stories,
        "merged": merged,
        "syndicated": syndicated,
    }


def story_provenance(story_id: int, org_id: int) -> list[dict[str, Any]]:
    """Return ordered list of source articles backing a story."""
    return q(
        """SELECT i.id, i.title, i.description, i.canonical_url, i.author, i.image_url,
                  i.published_at, i.discovered_at, i.metadata,
                  si.publisher_relationship, si.similarity_score, si.added_at,
                  s.id AS source_id, s.name AS source_name, s.publisher, s.tier,
                  s.reliability_weight, s.is_primary_source, s.feed_url
             FROM crypto_news_story_items si
             JOIN crypto_news_items i ON i.id = si.item_id
             JOIN crypto_news_sources s ON s.id = i.source_id
            WHERE si.story_id = %s AND si.org_id = %s
            ORDER BY CASE si.publisher_relationship
                       WHEN 'primary' THEN 0
                       WHEN 'independent' THEN 1
                       WHEN 'update' THEN 2
                       ELSE 3
                     END,
                     COALESCE(i.published_at, i.discovered_at) ASC,
                     i.id ASC""",
        (story_id, org_id),
    )


def get_story_basic(story_id: int, org_id: int) -> dict[str, Any] | None:
    return one("SELECT * FROM crypto_news_stories WHERE id = %s AND org_id = %s",
               (story_id, org_id))
