"""Article normalization: canonical URLs, excerpt hygiene, hashes, language & syndication hints."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import config
from .rss_parser import RawFeedEntry
from .utils import (
    canonicalize_url,
    ensure_utc,
    normalize_title,
    safe_external_url,
    strip_html,
    truncate_excerpt,
    utcnow,
)

#: Patterns revealing republished/syndicated origin (must not count as independent confirmation).
_SYNDICATION_RE = re.compile(
    r"(?:originally\s+(?:published|appeared)\s+(?:on|at|in)|"
    r"republished\s+(?:from|with\s+permission\s+from)|"
    r"this\s+article\s+(?:first|originally)\s+appeared|"
    r"syndicated\s+from|courtesy\s+of|"
    r"the\s+post\s+.{3,100}\s+appeared\s+first\s+on)\s+([A-Za-z0-9.\- ]{2,40})",
    re.IGNORECASE,
)

#: Common English stopwords for cheap deterministic language check.
_EN_WORDS = frozenset({
    "the", "and", "of", "to", "in", "a", "is", "for", "on", "with", "that", "as",
    "by", "from", "at", "has", "have", "its", "this", "will", "be", "are", "was",
    "after", "over", "new", "more", "says", "price", "market", "bitcoin", "crypto",
})

#: Trailing boilerplate publishers append to RSS excerpts.
_BOILERPLATE_RE = re.compile(
    r"\s*(?:the\s+post\s+.{1,160}\s+appeared\s+first\s+on\s+.{1,80}\.?|"
    r"read\s+more\s*(?:at|on)?\s*[:\-]?\s*\.{0,3}|"
    r"continue\s+reading\s*\.{0,3}|"
    r"\[&#8230;\]|\[\u2026\]|\[\.\.\.\])\s*$",
    re.IGNORECASE,
)


@dataclass(slots=True)
class NormalizedItem:
    source_id: int
    external_id: str | None
    title: str
    description: str
    canonical_url: str
    author: str | None
    image_url: str | None
    published_at: datetime | None
    discovered_at: datetime
    content_hash: str
    normalized_title: str
    language: str
    feed_categories: list[str]
    metadata: dict[str, Any]


def detect_language(text: str) -> str:
    if not text:
        return "en"
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return "en"
    ascii_ratio = sum(1 for ch in letters if ord(ch) < 128) / len(letters)
    if ascii_ratio < 0.65:
        return "other"
    tokens = re.findall(r"[a-z]+", text.lower())
    if len(tokens) >= 6:
        hits = sum(1 for t in tokens if t in _EN_WORDS)
        if hits / len(tokens) < 0.08:
            return "other"
    return "en"


def detect_syndication_hint(text: str) -> str | None:
    if not text:
        return None
    m = _SYNDICATION_RE.search(text)
    if not m:
        return None
    return m.group(1).strip(" .,:;\"'")[:60] or None


def normalize_entry(entry: RawFeedEntry, *, source_id: int, publisher: str) -> NormalizedItem | None:
    """Convert a ``RawFeedEntry`` into a safe, storage-ready ``NormalizedItem``.

    Only headlines and bounded short excerpts are kept; full article bodies are never stored.
    """
    title = strip_html(entry.title)[:400]
    canon_url = canonicalize_url(entry.url)
    if not title or not canon_url:
        return None

    raw_desc = strip_html(entry.description)
    syndicated_from = detect_syndication_hint(raw_desc)
    cleaned_desc = _BOILERPLATE_RE.sub("", raw_desc).strip()
    excerpt = truncate_excerpt(cleaned_desc, config.max_excerpt_chars())

    norm_title = normalize_title(title)
    if not norm_title:
        return None

    hash_input = f"{norm_title}|{canon_url}"
    content_hash = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()
    now = utcnow()
    published = ensure_utc(entry.published_at)
    # Guard against wildly future dates from broken feeds (allow small clock skew).
    if published and (published - now).total_seconds() > 3600 * 6:
        published = now

    meta = dict(entry.metadata or {})
    meta["original_url"] = entry.url
    meta["publisher"] = publisher
    if entry.categories:
        meta["feed_categories"] = entry.categories[:15]
    if syndicated_from:
        meta["syndicated_from"] = syndicated_from

    return NormalizedItem(
        source_id=source_id,
        external_id=(entry.external_id or "").strip()[:500] or None,
        title=title,
        description=excerpt,
        canonical_url=canon_url,
        author=strip_html(entry.author)[:200] if entry.author else None,
        image_url=safe_external_url(entry.image_url),
        published_at=published,
        discovered_at=now,
        content_hash=content_hash,
        normalized_title=norm_title[:400],
        language=detect_language(f"{title} {excerpt}"),
        feed_categories=[c.strip() for c in entry.categories if c.strip()][:15],
        metadata=meta,
    )
