"""HTTP feed fetching (SSRF-safe, conditional, rate-limit aware) and idempotent ingestion."""
from __future__ import annotations

import email.utils
import json
import logging
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import one, q
from ..safe import scrub
from . import config, normalization, rss_parser, sources
from .utils import UnsafeURL, utcnow, validate_feed_url

log = logging.getLogger(__name__)

_MAX_REDIRECTS = 5


class FetchError(RuntimeError):
    """Structured fetch failure carrying optional HTTP status and Retry-After seconds."""

    def __init__(self, message: str, *, status: int | None = None, retry_after_s: int | None = None):
        super().__init__(scrub(message)[:500])
        self.status = status
        self.retry_after_s = retry_after_s


@dataclass(slots=True)
class FetchResult:
    status: int
    body: bytes = b""
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    retry_after_s: int | None = None


def parse_retry_after(value: str | None, *, default: int = 300, maximum: int = 86400) -> int:
    if not value:
        return default
    raw = value.strip()
    if raw.isdigit():
        return max(1, min(maximum, int(raw)))
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = int((dt - utcnow()).total_seconds())
        return max(1, min(maximum, delta))
    except (TypeError, ValueError):
        return default


class _SSRFSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect target against SSRF rules before following."""

    def __init__(self, *, resolve_dns: bool = True) -> None:
        super().__init__()
        self._resolve_dns = resolve_dns
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._hops += 1
        if self._hops > _MAX_REDIRECTS:
            raise urllib.error.HTTPError(newurl, code, "Too many redirects", headers, fp)
        validate_feed_url(newurl, resolve_dns=self._resolve_dns)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_bounded(resp, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise FetchError(f"Feed response exceeded limit of {max_bytes} bytes.")
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_feed(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout: int | None = None,
    max_bytes: int | None = None,
    max_retries: int | None = None,
    resolve_dns: bool = True,
    opener: Any = None,
    sleep_fn=time.sleep,
) -> FetchResult:
    """Fetch a feed URL safely with ETag/Last-Modified, HTTP 429 handling, and retries."""
    validate_feed_url(url, resolve_dns=resolve_dns)
    timeout = timeout if timeout is not None else config.http_timeout_seconds()
    max_bytes = max_bytes if max_bytes is not None else config.max_response_bytes()
    retries = max_retries if max_retries is not None else config.max_retries()

    headers = {
        "User-Agent": config.USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, application/json;q=0.9, */*;q=0.5",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    http_opener = opener or urllib.request.build_opener(_SSRFSafeRedirectHandler(resolve_dns=resolve_dns))

    last_exc: FetchError | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with http_opener.open(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                resp_headers = getattr(resp, "headers", {}) or {}
                new_etag = resp_headers.get("ETag") or resp_headers.get("etag") or etag
                new_lm = resp_headers.get("Last-Modified") or resp_headers.get("last-modified") or last_modified
                if status == 304:
                    return FetchResult(status=304, etag=new_etag, last_modified=new_lm, not_modified=True)
                body = _read_bounded(resp, max_bytes)
                return FetchResult(status=status, body=body, etag=new_etag, last_modified=new_lm)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            hdrs = exc.headers or {}
            if code == 304:
                return FetchResult(
                    status=304,
                    etag=hdrs.get("ETag") or hdrs.get("etag") or etag,
                    last_modified=hdrs.get("Last-Modified") or hdrs.get("last-modified") or last_modified,
                    not_modified=True,
                )
            if code == 429:
                wait_s = parse_retry_after(hdrs.get("Retry-After") or hdrs.get("retry-after"))
                raise FetchError("Rate limited (HTTP 429)", status=429, retry_after_s=wait_s) from exc
            if code in (500, 502, 503, 504) and attempt + 1 < retries:
                last_exc = FetchError(f"HTTP {code}: {exc.reason}", status=code)
                sleep_fn(min(8.0, 0.5 * (2 ** attempt)))
                continue
            raise FetchError(f"HTTP {code}: {exc.reason}", status=code) from exc
        except UnsafeURL as exc:
            raise FetchError(f"Blocked unsafe URL: {exc}") from exc
        except FetchError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = FetchError(f"Network error: {type(exc).__name__}")
            if attempt + 1 < retries:
                sleep_fn(min(8.0, 0.5 * (2 ** attempt)))
                continue
            raise last_exc from exc
    raise last_exc or FetchError("Feed fetch failed after retries.")


def _record_source_success(
    source_id: int,
    *,
    status: int,
    etag: str | None,
    last_modified: str | None,
    added: int,
) -> None:
    q(
        """UPDATE crypto_news_sources
              SET etag = %s,
                  last_modified = %s,
                  last_fetched_at = now(),
                  last_success_at = now(),
                  last_error = NULL,
                  last_http_status = %s,
                  retry_after_until = NULL,
                  total_articles = total_articles + %s,
                  updated_at = now()
            WHERE id = %s""",
        (etag, last_modified, status, max(0, int(added)), source_id),
    )


def _record_source_error(
    source_id: int,
    *,
    error: str,
    status: int | None = None,
    retry_after_s: int | None = None,
) -> None:
    retry_until: datetime | None = None
    if retry_after_s and retry_after_s > 0:
        retry_until = utcnow() + timedelta(seconds=retry_after_s)
    q(
        """UPDATE crypto_news_sources
              SET last_fetched_at = now(),
                  last_error = %s,
                  last_http_status = %s,
                  failed_fetches = failed_fetches + 1,
                  retry_after_until = COALESCE(%s, retry_after_until),
                  updated_at = now()
            WHERE id = %s""",
        (scrub(error)[:500], status, retry_until, source_id),
    )


def save_normalized_item(org_id: int, item: normalization.NormalizedItem) -> tuple[int | None, bool]:
    """Idempotently persist one normalized article. Returns ``(item_id, inserted)``."""
    # Check existing by (source_id, external_id) first to avoid colliding on updated URLs.
    if item.external_id:
        existing = one(
            "SELECT id FROM crypto_news_items WHERE source_id = %s AND external_id = %s",
            (item.source_id, item.external_id),
        )
        if existing:
            return int(existing["id"]), False

    row = one(
        """INSERT INTO crypto_news_items
             (org_id, source_id, external_id, title, description, canonical_url, author,
              image_url, published_at, discovered_at, content_hash, normalized_title,
              language, metadata)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
           ON CONFLICT (org_id, canonical_url) DO NOTHING
           RETURNING id""",
        (
            org_id, item.source_id, item.external_id, item.title, item.description,
            item.canonical_url, item.author, item.image_url, item.published_at,
            item.discovered_at, item.content_hash, item.normalized_title,
            item.language, json.dumps(item.metadata, default=str),
        ),
    )
    if row is not None:
        return int(row["id"]), True
    existing = one(
        "SELECT id FROM crypto_news_items WHERE org_id = %s AND canonical_url = %s",
        (org_id, item.canonical_url),
    )
    return (int(existing["id"]), False) if existing else (None, False)


def ingest_source(
    source: dict[str, Any],
    *,
    fetch_fn=fetch_feed,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    """Fetch, parse, normalize, and store articles for a single source. Never raises."""
    source_id = int(source["id"])
    org_id = int(source["org_id"])
    try:
        res = fetch_fn(
            source["feed_url"],
            etag=source.get("etag"),
            last_modified=source.get("last_modified"),
            resolve_dns=resolve_dns,
        )
    except (FetchError, UnsafeURL) as exc:
        status = getattr(exc, "status", None)
        retry_after = getattr(exc, "retry_after_s", None)
        _record_source_error(source_id, error=str(exc), status=status, retry_after_s=retry_after)
        return {"source_id": source_id, "name": source["name"], "ok": False, "error": str(exc),
                "status": status, "added": 0, "skipped": 0}
    except Exception as exc:  # noqa: BLE001 - isolate every source failure
        msg = f"Unexpected fetch error: {type(exc).__name__}"
        log.exception("crypto_news ingest fetch failed for source %s", source_id)
        _record_source_error(source_id, error=msg)
        return {"source_id": source_id, "name": source["name"], "ok": False, "error": msg,
                "status": None, "added": 0, "skipped": 0}

    if res.not_modified:
        _record_source_success(source_id, status=304, etag=res.etag,
                               last_modified=res.last_modified, added=0)
        return {"source_id": source_id, "name": source["name"], "ok": True, "not_modified": True,
                "status": 304, "added": 0, "skipped": 0}

    try:
        raw_entries = rss_parser.parse_feed(res.body, feed_type=source.get("feed_type") or "rss")
    except rss_parser.FeedParseError as exc:
        _record_source_error(source_id, error=str(exc), status=res.status)
        return {"source_id": source_id, "name": source["name"], "ok": False, "error": str(exc),
                "status": res.status, "added": 0, "skipped": 0}

    added, skipped = 0, 0
    for raw in raw_entries:
        norm = normalization.normalize_entry(
            raw, source_id=source_id, publisher=source.get("publisher") or source["name"]
        )
        if norm is None:
            skipped += 1
            continue
        _item_id, inserted = save_normalized_item(org_id, norm)
        if inserted:
            added += 1
        else:
            skipped += 1

    _record_source_success(source_id, status=res.status, etag=res.etag,
                           last_modified=res.last_modified, added=added)
    return {"source_id": source_id, "name": source["name"], "ok": True, "status": res.status,
            "added": added, "skipped": skipped, "parsed": len(raw_entries)}


def ingest_org(
    org_id: int,
    *,
    force: bool = False,
    fetch_fn=fetch_feed,
    resolve_dns: bool = True,
) -> dict[str, Any]:
    """Ingest all due enabled sources for ``org_id`` with bounded concurrency."""
    due = sources.due_sources(org_id, force=force)
    if not due:
        return {"org_id": org_id, "sources_checked": 0, "added": 0, "failed": 0, "results": []}

    max_workers = min(len(due), config.max_concurrent_fetches())
    results: list[dict[str, Any]] = []
    if max_workers <= 1:
        for src in due:
            results.append(ingest_source(src, fetch_fn=fetch_fn, resolve_dns=resolve_dns))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(ingest_source, src, fetch_fn=fetch_fn, resolve_dns=resolve_dns)
                    for src in due]
            for fut in as_completed(futs):
                results.append(fut.result())

    added = sum(r.get("added", 0) for r in results)
    failed = sum(1 for r in results if not r.get("ok"))
    return {
        "org_id": org_id,
        "sources_checked": len(results),
        "added": added,
        "failed": failed,
        "results": results,
    }


def test_source(source: dict[str, Any], *, fetch_fn=fetch_feed, resolve_dns: bool = True) -> dict[str, Any]:
    """Probe a single feed URL without mutating `crypto_news_items`."""
    try:
        res = fetch_fn(source["feed_url"], resolve_dns=resolve_dns, max_retries=1)
        entries = rss_parser.parse_feed(res.body, feed_type=source.get("feed_type") or "rss",
                                        max_items=5)
        sample = [{"title": e.title, "url": e.url,
                   "published_at": e.published_at.isoformat() if e.published_at else None}
                  for e in entries[:5]]
        return {"ok": True, "status": res.status, "entries_found": len(entries), "sample": sample}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": scrub(str(exc))[:300]}
