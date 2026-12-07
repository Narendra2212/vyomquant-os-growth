"""The comments inbox: replies to everything this app published, in one place.

A sweep picks published posts from the last INBOX_DAYS days whose comments have not been read
for INBOX_INTERVAL_MINUTES, and queues one `social_comments_fetch` job per post. Each job reads
the post's comments through `engage.comments`, stores the new ones, and emits
`comment.received` for each. Replying goes through `engage.reply`, which runs the compliance
gate first.

Platforms that do not offer comments to this app (see engage.py) are skipped by the sweep
rather than retried forever.
"""
from __future__ import annotations

import logging
import os

from .. import connectors, jobs
from ..db import one, q
from . import engage

log = logging.getLogger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def days() -> int:
    return _int_env("INBOX_DAYS", 14)


def interval_minutes() -> int:
    return _int_env("INBOX_INTERVAL_MINUTES", 30)


def sweep_comments(batch: int = 40) -> int:
    rows = q("""SELECT id, org_id FROM social_platform_targets
                 WHERE status = 'published' AND platform = ANY(%s)
                   AND published_at > now() - make_interval(days => %s)
                   AND (comments_checked_at IS NULL
                        OR comments_checked_at < now() - make_interval(mins => %s))
              ORDER BY comments_checked_at NULLS FIRST LIMIT %s""",
             (list(engage.READERS), days(), interval_minutes(), batch))
    bucket = int(__import__("time").time() // (interval_minutes() * 60))
    for r in rows:
        jobs.enqueue("social_comments_fetch", {"target_id": r["id"]}, org_id=r["org_id"],
                     idempotency_key=f"comments:{r['id']}:{bucket}", max_attempts=2)
    return len(rows)


def fetch(target_id: int) -> int:
    """Read one post's comments and store the new ones. Returns how many were new."""
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target_id,))
    if target is None:
        return 0
    try:
        found = engage.comments(target)
    except Exception as exc:  # noqa: BLE001 - shown on the inbox; retried at the next interval
        q("""UPDATE social_platform_targets SET comments_checked_at = now(), comments_error = %s
              WHERE id = %s""", (str(exc)[:300], target_id))
        return 0
    new = 0
    from .. import webhooks
    for c in found:
        row = one("""INSERT INTO social_comments (org_id, target_id, platform, external_id,
                                parent_id, author, author_handle, body, url, posted_at)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                     ON CONFLICT (platform, external_id, target_id) DO NOTHING RETURNING *""",
                  (target["org_id"], target_id, target["platform"], c.external_id, c.parent_id,
                   c.author[:200], c.author_handle[:200], c.body[:5000], c.url[:500],
                   str(c.created_at)[:64]))
        if row:
            new += 1
            webhooks.emit(target["org_id"], "comment.received", f"comment:{row['id']}",
                          public(row))
    q("""UPDATE social_platform_targets SET comments_checked_at = now(), comments_error = ''
          WHERE id = %s""", (target_id,))
    return new


@jobs.handler("social_comments_fetch")
def fetch_job(job: dict) -> dict:
    payload = job["payload"] if isinstance(job["payload"], dict) else {}
    return {"new": fetch(int(payload["target_id"]))}


def public(c: dict) -> dict:
    """The fields the API and webhooks expose for a comment."""
    return {"id": c["id"], "target_id": c["target_id"], "platform": c["platform"],
            "author": c["author"], "author_handle": c["author_handle"], "body": c["body"],
            "url": c["url"], "posted_at": c["posted_at"], "status": c["status"],
            "reply_text": c["reply_text"], "replied_at": c.get("replied_at")}


def list_comments(org_id: int, *, status: str = "", platform: str = "", limit: int = 100,
                  offset: int = 0) -> list[dict]:
    where, params = ["c.org_id = %s"], [org_id]
    if status:
        where.append("c.status = %s")
        params.append(status)
    else:
        where.append("c.status <> 'archived'")
    if platform:
        where.append("c.platform = %s")
        params.append(platform)
    params += [min(max(limit, 1), 200), max(offset, 0)]
    return q(f"""SELECT c.*, i.title AS post_title, t.external_url AS post_url,
                        d.destination_name
                   FROM social_comments c
                   JOIN social_platform_targets t ON t.id = c.target_id
                   JOIN social_content_items i ON i.id = t.item_id
              LEFT JOIN social_destinations d ON d.id = t.destination_id
                  WHERE {' AND '.join(where)}
               ORDER BY c.fetched_at DESC, c.id DESC LIMIT %s OFFSET %s""", tuple(params))


def counts(org_id: int) -> dict:
    row = one("""SELECT count(*) FILTER (WHERE status = 'new') AS new,
                        count(*) FILTER (WHERE status <> 'archived') AS open
                   FROM social_comments WHERE org_id = %s""", (org_id,)) or {}
    return {"new": int(row.get("new") or 0), "open": int(row.get("open") or 0)}


def get(org_id: int, comment_id: int) -> dict | None:
    return one("SELECT * FROM social_comments WHERE id = %s AND org_id = %s",
               (comment_id, org_id))


def set_status(org_id: int, comment_id: int, status: str) -> None:
    if status not in ("new", "read", "archived"):
        raise ValueError("status")
    q("UPDATE social_comments SET status = %s WHERE id = %s AND org_id = %s",
      (status, comment_id, org_id))


def reply(org_id: int, comment_id: int, text: str, user_id: int | None) -> dict:
    """Reply to one comment from the account the post went out from."""
    c = get(org_id, comment_id)
    if c is None:
        raise connectors.ConnectorError("No such comment.")
    target = one("SELECT * FROM social_platform_targets WHERE id = %s AND org_id = %s",
                 (c["target_id"], org_id))
    if target is None:
        raise connectors.ConnectorError("The post this comment belongs to is gone.")
    sent = engage.reply(target, text, parent_id=c["external_id"])
    q("""UPDATE social_comments SET status = 'replied', reply_text = %s, reply_id = %s,
                replied_by = %s, replied_at = now() WHERE id = %s""",
      (text.strip()[:5000], str(sent.get("id") or ""), user_id, comment_id))
    return sent
