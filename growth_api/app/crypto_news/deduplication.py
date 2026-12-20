"""Deterministic + fuzzy duplicate detection and syndication identification."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import config
from .utils import ensure_utc, normalize_title

#: Common stop words ignored during token similarity so boilerplate never causes false merges.
_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for", "of", "with",
    "by", "from", "as", "is", "are", "was", "were", "be", "been", "being", "has", "have",
    "had", "will", "would", "could", "should", "may", "might", "can", "into", "over",
    "after", "before", "about", "amid", "says", "said", "new", "report", "reports",
    "update", "breaking", "exclusive", "how", "why", "what", "when", "where", "who",
    "crypto", "cryptocurrency", "market", "markets", "news", "price", "prices",
})

#: Generic crypto terms that must NEVER by themselves trigger story merging.
_GENERIC_ENTITIES = frozenset({"btc", "bitcoin", "eth", "ethereum", "crypto", "defi", "web3"})


@dataclass(frozen=True, slots=True)
class MatchResult:
    is_match: bool
    similarity: float
    reason: str
    relationship: str  # 'independent' | 'syndicated' | 'update'


def significant_tokens(text: str) -> set[str]:
    norm = normalize_title(text)
    return {t for t in re.findall(r"[a-z0-9]{2,}", norm) if t not in _STOPWORDS}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


def title_similarity(title_a: str, title_b: str) -> float:
    na = normalize_title(title_a)
    nb = normalize_title(title_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta = significant_tokens(na)
    tb = significant_tokens(nb)
    tok_sim = jaccard(ta, tb)
    seq_sim = difflib.SequenceMatcher(None, na, nb).ratio()
    return round(0.6 * tok_sim + 0.4 * seq_sim, 4)


def description_similarity(desc_a: str, desc_b: str) -> float:
    ta = significant_tokens(desc_a)
    tb = significant_tokens(desc_b)
    if len(ta) < 4 or len(tb) < 4:
        return 0.0
    return round(jaccard(ta, tb), 4)


def hours_apart(dt_a: datetime | None, dt_b: datetime | None) -> float | None:
    a = ensure_utc(dt_a)
    b = ensure_utc(dt_b)
    if a is None or b is None:
        return None
    return abs((a - b).total_seconds()) / 3600.0


def is_syndicated_copy(
    item: dict[str, Any],
    existing_item: dict[str, Any],
    *,
    title_sim: float,
    desc_sim: float,
) -> bool:
    """Detect whether ``item`` is a syndicated/republished copy rather than independent reporting."""
    pub_a = (item.get("publisher") or "").strip().lower()
    pub_b = (existing_item.get("publisher") or "").strip().lower()
    if pub_a and pub_b and pub_a == pub_b:
        return True

    meta = item.get("metadata") or {}
    if isinstance(meta, dict) and meta.get("syndicated_from"):
        return True

    # Near-identical headline AND near-identical excerpt strongly indicates wire syndication.
    if title_sim >= 0.90 and desc_sim >= 0.72:
        return True
    if title_sim >= 0.97:
        return True
    return False


def match_item_to_story(
    item: dict[str, Any],
    story: dict[str, Any],
    story_items: list[dict[str, Any]],
    *,
    title_threshold: float | None = None,
    cluster_threshold: float | None = None,
    window_hours: int | None = None,
) -> MatchResult:
    """Evaluate deterministic then fuzzy match between an article and a candidate story."""
    t_thresh = title_threshold if title_threshold is not None else config.duplicate_title_threshold()
    c_thresh = cluster_threshold if cluster_threshold is not None else config.cluster_similarity_threshold()
    max_hours = window_hours if window_hours is not None else config.cluster_window_hours()

    item_url = (item.get("canonical_url") or "").strip()
    item_norm = (item.get("normalized_title") or normalize_title(item.get("title") or "")).strip()
    item_time = item.get("published_at") or item.get("discovered_at")
    item_pub = (item.get("publisher") or "").strip().lower()

    # 1. Time window check against story lifetime.
    gap = hours_apart(item_time, story.get("latest_seen_at") or story.get("first_seen_at"))
    if gap is not None and gap > max_hours:
        return MatchResult(False, 0.0, "outside_time_window", "independent")

    # 2. Deterministic checks against linked items.
    for existing in story_items:
        if item_url and item_url == (existing.get("canonical_url") or "").strip():
            return MatchResult(True, 1.0, "canonical_url", "syndicated")
        ex_norm = (existing.get("normalized_title") or normalize_title(existing.get("title") or "")).strip()
        if item_norm and ex_norm and item_norm == ex_norm:
            ex_pub = (existing.get("publisher") or "").strip().lower()
            rel = "syndicated" if (ex_pub and item_pub and ex_pub == item_pub) else "syndicated"
            return MatchResult(True, 1.0, "exact_normalized_title", rel)

    # 3. Title & description similarity against story primary title and linked items.
    best_t_sim = title_similarity(item.get("title") or "", story.get("primary_title") or "")
    best_d_sim = description_similarity(item.get("description") or "", story.get("summary") or "")
    best_existing = story_items[0] if story_items else {}
    for existing in story_items:
        ts = title_similarity(item.get("title") or "", existing.get("title") or "")
        ds = description_similarity(item.get("description") or "", existing.get("description") or "")
        if ts > best_t_sim or (ts == best_t_sim and ds > best_d_sim):
            best_t_sim = ts
            best_d_sim = ds
            best_existing = existing

    # Prevent merging unrelated stories solely because they share BTC/ETH.
    item_tokens = significant_tokens(item.get("title") or "") - _GENERIC_ENTITIES
    story_tokens = significant_tokens(story.get("primary_title") or "") - _GENERIC_ENTITIES
    shared_specific = item_tokens & story_tokens

    # Weighted combined score (title carries primary weight; description & specific tokens refine).
    combined = 0.65 * best_t_sim + 0.25 * best_d_sim + 0.10 * jaccard(item_tokens, story_tokens)

    is_dup = best_t_sim >= t_thresh
    is_cluster = (best_t_sim >= c_thresh and len(shared_specific) >= 2) or (
        combined >= max(c_thresh, 0.50) and len(shared_specific) >= 2
    )
    if not (is_dup or is_cluster):
        return MatchResult(False, round(combined, 4), "below_threshold", "independent")

    existing_pub = (best_existing.get("publisher") or "").strip().lower()
    if existing_pub and item_pub and existing_pub == item_pub:
        rel = "syndicated" if best_t_sim >= 0.85 else "update"
    elif is_syndicated_copy(item, best_existing, title_sim=best_t_sim, desc_sim=best_d_sim):
        rel = "syndicated"
    else:
        rel = "independent"

    return MatchResult(
        True,
        round(max(best_t_sim, combined), 4),
        "title_duplicate" if is_dup else "topic_cluster",
        rel,
    )
