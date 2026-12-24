"""What Google Search says about the blog: clicks, impressions, position, and the searches behind them.

Read once a day from the Search Console API with a service account that can only read
(`GSC_SERVICE_ACCOUNT_JSON`, and `GSC_PROPERTY` when it is not `sc-domain:vyomquant.in`). Without the key nothing
here runs, and the writer and the Blog page work without it.

Google's figures arrive two to three days late, and it leaves out rare searches to protect the people
who made them, so the searches of a page add up to less than its total.
"""
from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from . import blogseo, connectors, jobs
from .db import one, q, tq, tx

log = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
#: Fixed here. The key file names a token address too, and a file is not a reason to send a signed
#: request somewhere else.
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/webmasters/v3/sites"
#: Days Google needs before a day's figures are final.
DELAY = 3
FIRST_READ = 90
ROWS = 25_000


def enabled() -> bool:
    return bool(connectors._env("GSC_SERVICE_ACCOUNT_JSON"))


def _property() -> str:
    return connectors._env("GSC_PROPERTY") or "sc-domain:vyomquant.in"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _open(request: urllib.request.Request) -> dict:
    with urllib.request.urlopen(request, timeout=40) as reply:
        return json.loads(reply.read(30_000_000))


def _token() -> str:
    try:
        account = json.loads(connectors._env("GSC_SERVICE_ACCOUNT_JSON"))
        key = serialization.load_pem_private_key(account["private_key"].encode(), None)
        email = account["client_email"]
    except (ValueError, KeyError, TypeError, AttributeError):
        # The reason is not repeated: it could quote the key.
        raise ValueError("The Search Console key is not a service account key.") from None
    now = int(time.time())
    parts = [{"alg": "RS256", "typ": "JWT"},
             {"iss": email, "scope": SCOPE, "aud": TOKEN_URL, "iat": now, "exp": now + 3600}]
    unsigned = ".".join(_b64(json.dumps(p).encode()) for p in parts)
    signature = key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
    body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                   "assertion": f"{unsigned}.{_b64(signature)}"}).encode()
    return _open(urllib.request.Request(TOKEN_URL, data=body))["access_token"]


def _report(token: str, start: date, end: date, dimensions: list[str], blog_only: bool = True) -> list[dict]:
    query: dict = {"startDate": start.isoformat(), "endDate": end.isoformat(), "dimensions": dimensions,
                   "rowLimit": ROWS}
    if blog_only:
        query["dimensionFilterGroups"] = [{"filters": [
            {"dimension": "page", "operator": "contains", "expression": "/blog/"}]}]
    url = f"{API}/{urllib.parse.quote(_property(), safe='')}/searchAnalytics/query"
    return _open(urllib.request.Request(url, data=json.dumps(query).encode(), headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})).get("rows") or []


def slug_of(page: str) -> str:
    path = urllib.parse.urlsplit(page).path.strip("/").split("/")
    return path[1] if len(path) == 2 and path[0] == "blog" else ""


def _merge(rows: list[tuple[tuple, dict]]) -> list[tuple]:
    """One row per key. Google lists two spellings of an address (with www, with #part) apart."""
    out: dict[tuple, list[float]] = {}
    for key, row in rows:
        total = out.setdefault(key, [0, 0, 0.0])
        shown = int(row.get("impressions") or 0)
        total[0] += int(row.get("clicks") or 0)
        total[1] += shown
        total[2] += float(row.get("position") or 0) * shown
    return [(*key, c, i, p / i if i else 0) for key, (c, i, p) in out.items()]


def sync() -> dict:
    """Read the days that are new, and the searches of the last 28 days."""
    token = _token()
    end = datetime.now(timezone.utc).date() - timedelta(days=DELAY)
    last = one("SELECT max(day) AS day FROM blog_search_days")["day"]
    # The newest days are read again, because Google still corrects them.
    start = min(last - timedelta(days=4), end) if last else end - timedelta(days=FIRST_READ)
    month = end - timedelta(days=27)
    days = _merge([((slug_of(r["keys"][1]), r["keys"][0]), r)
                   for r in _report(token, start, end, ["date", "page"]) if slug_of(r["keys"][1])])
    searches = _merge([((slug_of(r["keys"][0]), r["keys"][1][:200]), r)
                       for r in _report(token, month, end, ["page", "query"]) if slug_of(r["keys"][0])])
    site = _merge([(("", r["keys"][0][:200]), r)
                   for r in _report(token, month, end, ["query"], blog_only=False)[:500]])
    with tx() as c:
        for row in days:
            tq(c, """INSERT INTO blog_search_days (slug, day, clicks, impressions, position)
                     VALUES (%s,%s,%s,%s,%s) ON CONFLICT (slug, day) DO UPDATE
                        SET clicks = EXCLUDED.clicks, impressions = EXCLUDED.impressions,
                            position = EXCLUDED.position""", row)
        tq(c, "DELETE FROM blog_search_queries")
        for row in [*searches, *site]:
            tq(c, """INSERT INTO blog_search_queries (slug, query, clicks, impressions, position)
                     VALUES (%s,%s,%s,%s,%s)""", row)
        tq(c, """INSERT INTO blog_search_state (id, synced_at, error) VALUES (1, now(), '')
                 ON CONFLICT (id) DO UPDATE SET synced_at = now(), error = ''""")
    return {"days": len(days), "queries": len(searches) + len(site)}


def _reason(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return {400: "Google refused the key or the request. Create a new key for the service account.",
                401: "Google refused the key. Create a new one for the service account.",
                403: f"The service account may not read {_property()}. In Search Console, add its email address "
                     "under Settings, Users and permissions, and check that the Search Console API is on.",
                404: f"Search Console has no property {_property()}."}.get(
                    exc.code, f"Google answered with error {exc.code}.")
    return str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) \
        else "Google could not be reached."


@jobs.handler("blog_search_sync")
def sync_job(job: dict) -> dict:
    if not enabled():
        return {"skipped": "no key"}
    try:
        done = sync()
    except Exception as exc:  # noqa: BLE001 -- shown on the Blog page; tomorrow tries again
        reason = _reason(exc)
        log.warning("search console sync failed: %s (%s)", reason, type(exc).__name__)
        q("""INSERT INTO blog_search_state (id, error) VALUES (1, %s)
             ON CONFLICT (id) DO UPDATE SET error = EXCLUDED.error""", (reason,))
        return {"failed": reason}
    from . import blogadvice
    blogadvice.announce()
    return done


def request_sync(key: str) -> None:
    from . import blog
    jobs.enqueue("blog_search_sync", {}, org_id=blog.org_id(), idempotency_key=f"blog-search:{key}", max_attempts=1)


def sweep() -> None:
    if enabled():
        request_sync(f"{datetime.now(timezone.utc):%Y%m%d}")


def state() -> dict:
    return one("SELECT * FROM blog_search_state WHERE id = 1") or {"synced_at": None, "error": ""}


def queries_of(slug: str, limit: int = 25) -> list[dict]:
    return q("""SELECT * FROM blog_search_queries WHERE slug = %s
                 ORDER BY impressions DESC, clicks DESC, query LIMIT %s""", (slug, limit)) if slug else []


def site_queries(topic: str = "", limit: int = 30) -> list[str]:
    """What people type when Google shows them this website, the most shown first. With a topic, only
    searches that share a word with it."""
    rows = q("""SELECT query FROM blog_search_queries WHERE slug = '' AND query !~* 'vyom'
                 ORDER BY impressions DESC, query LIMIT 300""")
    about = blogseo._stems(topic)
    return [r["query"] for r in rows if not topic or about & blogseo._stems(r["query"])][:limit]
