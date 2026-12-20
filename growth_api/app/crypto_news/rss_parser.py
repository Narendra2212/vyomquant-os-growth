"""Safe parser for RSS 2.0, RSS 1.0/RDF, Atom 1.0, and JSON feeds.

Uses stdlib ``xml.etree.ElementTree`` with strict DTD/ENTITY rejection before parsing to prevent
XXE and entity-expansion attacks without adding heavy XML dependencies.
"""
from __future__ import annotations

import email.utils
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .utils import ensure_utc, safe_external_url, strip_html

#: Pattern rejecting DTDs and XML entity declarations (blocks XXE and billion-laughs).
_UNSAFE_XML_DECL = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

#: Strip leading UTF-8 BOM and accidental whitespace/control chars before XML declaration.
_CTRL_XML_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class FeedParseError(ValueError):
    """Raised when a feed payload is unsafe, malformed, or unsupported."""


@dataclass(slots=True)
class RawFeedEntry:
    external_id: str | None
    title: str
    url: str
    description: str = ""
    author: str | None = None
    image_url: str | None = None
    published_at: datetime | None = None
    categories: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def _local(tag: str) -> str:
    """Return local XML tag name without namespace prefix."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[1].lower()
    return tag.lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local(child.tag) in wanted:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    # Try ISO-8601 first (Atom, JSON Feed, some RSS).
    iso = raw.replace("Z", "+00:00") if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso)
        return ensure_utc(dt)
    except ValueError:
        pass
    # Try RFC 2822 / RFC 822 (RSS 2.0).
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return ensure_utc(dt)
    except (TypeError, ValueError):
        return None


def _extract_rss_image(item: ET.Element) -> str | None:
    for child in item:
        name = _local(child.tag)
        if name in ("content", "thumbnail") and child.attrib.get("url"):
            mtype = (child.attrib.get("type") or "").lower()
            medium = (child.attrib.get("medium") or "").lower()
            if name == "thumbnail" or medium == "image" or mtype.startswith("image/") or not mtype:
                url = safe_external_url(child.attrib.get("url"))
                if url:
                    return url
        if name == "enclosure":
            mtype = (child.attrib.get("type") or "").lower()
            if mtype.startswith("image/"):
                url = safe_external_url(child.attrib.get("url"))
                if url:
                    return url
    return None


def _parse_rss_item(item: ET.Element) -> RawFeedEntry | None:
    title = strip_html(_child_text(item, "title"))
    link = _child_text(item, "link")
    if not link:
        for child in item:
            if _local(child.tag) == "link" and child.attrib.get("href"):
                link = child.attrib["href"].strip()
                break
    url = safe_external_url(link)
    if not title or not url:
        return None

    guid = _child_text(item, "guid", "id") or None
    # Prefer short description; fall back to content:encoded excerpt only when description is absent.
    desc = _child_text(item, "description", "summary")
    if not desc:
        for child in item:
            if _local(child.tag) == "encoded":
                desc = "".join(child.itertext()).strip()
                if desc:
                    break
    author = _child_text(item, "creator", "author") or None
    pub_raw = _child_text(item, "pubdate", "date", "published", "updated")
    categories = [
        strip_html("".join(c.itertext()))
        for c in item
        if _local(c.tag) == "category" and "".join(c.itertext()).strip()
    ]
    image_url = _extract_rss_image(item)
    return RawFeedEntry(
        external_id=guid[:500] if guid else None,
        title=title,
        url=url,
        description=desc,
        author=strip_html(author)[:200] if author else None,
        image_url=image_url,
        published_at=_parse_date(pub_raw),
        categories=[c for c in categories if c][:20],
        metadata={"feed_format": "rss"},
    )


def _parse_atom_entry(entry: ET.Element) -> RawFeedEntry | None:
    title = strip_html(_child_text(entry, "title"))
    link = ""
    fallback_link = ""
    image_url = None
    for child in entry:
        if _local(child.tag) == "link":
            href = (child.attrib.get("href") or "").strip()
            rel = (child.attrib.get("rel") or "alternate").lower()
            mtype = (child.attrib.get("type") or "").lower()
            if rel == "alternate" and href:
                link = href
                break
            if rel == "enclosure" and mtype.startswith("image/") and href and not image_url:
                image_url = safe_external_url(href)
            if not fallback_link and href and rel in ("", "self", "related"):
                fallback_link = href
    url = safe_external_url(link or fallback_link)
    if not title or not url:
        return None

    ext_id = _child_text(entry, "id") or None
    desc = _child_text(entry, "summary") or _child_text(entry, "content")
    author = None
    for child in entry:
        if _local(child.tag) == "author":
            author = _child_text(child, "name") or "".join(child.itertext()).strip() or None
            if author:
                break
    pub_raw = _child_text(entry, "published", "updated")
    categories = []
    for child in entry:
        if _local(child.tag) == "category":
            term = child.attrib.get("label") or child.attrib.get("term") or "".join(child.itertext())
            clean = strip_html(term)
            if clean:
                categories.append(clean)
    if not image_url:
        image_url = _extract_rss_image(entry)
    return RawFeedEntry(
        external_id=ext_id[:500] if ext_id else None,
        title=title,
        url=url,
        description=desc,
        author=strip_html(author)[:200] if author else None,
        image_url=image_url,
        published_at=_parse_date(pub_raw),
        categories=categories[:20],
        metadata={"feed_format": "atom"},
    )


def parse_json_feed(payload: bytes) -> list[RawFeedEntry]:
    """Parse JSON Feed (https://jsonfeed.org/) or simple `{items: [...]}` responses."""
    try:
        data = json.loads(payload.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise FeedParseError(f"Malformed JSON feed: {exc}") from exc
    if not isinstance(data, dict):
        raise FeedParseError("JSON feed root must be an object.")
    raw_items = data.get("items") or data.get("articles") or data.get("entries")
    if not isinstance(raw_items, list):
        raise FeedParseError("JSON feed contains no 'items' list.")

    entries: list[RawFeedEntry] = []
    for obj in raw_items:
        if not isinstance(obj, dict):
            continue
        title = strip_html(obj.get("title") or "")
        url = safe_external_url(obj.get("url") or obj.get("external_url") or obj.get("link"))
        if not title or not url:
            continue
        ext_id = str(obj.get("id") or "").strip() or None
        desc = str(obj.get("summary") or obj.get("description") or obj.get("content_text") or "")
        author_val = obj.get("author")
        if not author_val and isinstance(obj.get("authors"), list) and obj["authors"]:
            first = obj["authors"][0]
            author_val = first.get("name") if isinstance(first, dict) else str(first)
        elif isinstance(author_val, dict):
            author_val = author_val.get("name")
        tags = obj.get("tags") or obj.get("categories") or []
        if not isinstance(tags, list):
            tags = []
        image_url = safe_external_url(obj.get("image") or obj.get("banner_image"))
        pub_raw = str(obj.get("date_published") or obj.get("published_at") or obj.get("date_modified") or "")
        entries.append(RawFeedEntry(
            external_id=ext_id[:500] if ext_id else None,
            title=title,
            url=url,
            description=desc,
            author=strip_html(str(author_val))[:200] if author_val else None,
            image_url=image_url,
            published_at=_parse_date(pub_raw),
            categories=[strip_html(str(t)) for t in tags if str(t).strip()][:20],
            metadata={"feed_format": "json"},
        ))
    return entries


def parse_feed(payload: bytes, *, feed_type: str = "rss", max_items: int = 100) -> list[RawFeedEntry]:
    """Parse RSS 2.0, RSS 1.0/RDF, Atom 1.0, or JSON Feed safely."""
    if not payload or not payload.strip():
        raise FeedParseError("Feed response body is empty.")
    if feed_type == "json":
        return parse_json_feed(payload)[:max_items]

    raw = payload.lstrip(b"\xef\xbb\xbf").strip()
    if _UNSAFE_XML_DECL.search(raw):
        raise FeedParseError("Unsafe XML declaration (DOCTYPE/ENTITY) rejected.")
    raw = _CTRL_XML_RE.sub(b"", raw)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise FeedParseError(f"Malformed XML feed: {exc}") from exc

    root_tag = _local(root.tag)
    entries: list[RawFeedEntry] = []
    if root_tag == "feed":
        for child in root:
            if _local(child.tag) == "entry":
                parsed = _parse_atom_entry(child)
                if parsed:
                    entries.append(parsed)
    elif root_tag in ("rss", "rdf"):
        for elem in root.iter():
            if _local(elem.tag) == "item":
                parsed = _parse_rss_item(elem)
                if parsed:
                    entries.append(parsed)
    else:
        # Unknown root: attempt to discover item/entry children safely.
        for elem in root.iter():
            name = _local(elem.tag)
            if name == "item":
                parsed = _parse_rss_item(elem)
                if parsed:
                    entries.append(parsed)
            elif name == "entry":
                parsed = _parse_atom_entry(elem)
                if parsed:
                    entries.append(parsed)
        if not entries:
            raise FeedParseError(f"Unsupported feed root element <{root_tag}>.")

    return entries[:max_items]
