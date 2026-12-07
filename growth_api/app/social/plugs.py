"""Plugs: act automatically when a post this app published takes off.

A plug says "when a post on <platform> reaches <threshold> <metric> within <days> days of
publishing, do <action>". Actions:

    repost     repost/boost it from the same account (X, Bluesky, Mastodon, Threads)
    reply      add a reply under it, e.g. a link or a call to action (every platform that
               takes replies; the text passes the compliance gate)
    crosspost  publish it again to other destinations as a new item; it waits for approval
               unless the plug is set to auto-approve (owner only)

The sweep reads the latest metrics the analytics sync already collected, so a plug costs no
extra API calls to evaluate. A plug fires at most once per post (`social_plug_runs` is unique
on the pair), and fires through a queued job so a platform outage retries instead of being lost.
"""
from __future__ import annotations

import logging

from .. import connectors, jobs
from ..db import one, q
from . import engage

log = logging.getLogger(__name__)

#: Plug metric -> the keys platforms use for it (see each connector's `metrics`).
METRIC_KEYS = {
    "likes": ("like_count", "likes", "favourites", "reactions", "likeCount", "score"),
    "reposts": ("retweet_count", "reposts", "reblogs", "shares", "repost_count",
                "quote_count", "quotes"),
    "comments": ("reply_count", "replies", "comments", "comment_count", "num_comments",
                 "commentCount"),
    "views": ("impression_count", "views", "viewCount", "impressions", "page_views"),
    "score": ("score",),
}
ACTIONS = ("repost", "reply", "crosspost")


def metric_value(values: dict, metric: str) -> int:
    keys = METRIC_KEYS.get(metric, (metric,))
    found = [int(v) for k, v in (values or {}).items()
             if k in keys and isinstance(v, (int, float))]
    return max(found) if found else 0


def create(org_id: int, user, *, name: str, platform: str, metric: str, threshold: int,
           action: str, reply_text: str = "", destination_ids: list[int] | None = None,
           auto_approve: bool = False, within_days: int = 7) -> dict:
    if metric not in METRIC_KEYS:
        raise ValueError(f"Unknown metric {metric!r}.")
    if action not in ACTIONS:
        raise ValueError(f"Unknown action {action!r}.")
    if int(threshold) < 1:
        raise ValueError("The threshold must be at least 1.")
    if action == "reply" and not reply_text.strip():
        raise ValueError("A reply plug needs the reply text.")
    if action == "repost" and platform and not engage.can("repost", platform):
        raise ValueError(f"{platform} does not offer reposting to this app.")
    if action == "crosspost" and not destination_ids:
        raise ValueError("A crosspost plug needs at least one destination to post to.")
    if auto_approve and (user or {}).get("role") != "owner":
        raise ValueError("Only the owner can let a plug approve its own posts.")
    ids = [int(i) for i in destination_ids or []]
    if ids:
        mine = {r["id"] for r in q("SELECT id FROM social_destinations WHERE org_id = %s "
                                   "AND id = ANY(%s)", (org_id, ids))}
        if mine != set(ids):
            raise ValueError("A chosen destination does not belong to this workspace.")
    return one("""INSERT INTO social_plugs (org_id, name, platform, metric, threshold, action,
                         reply_text, destination_ids, auto_approve, within_days, created_by)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
               (org_id, name.strip()[:120] or f"{action} at {threshold} {metric}", platform,
                metric, int(threshold), action, reply_text.strip()[:2000], ids,
                bool(auto_approve), max(1, min(60, int(within_days))), (user or {}).get("id")))


def list_plugs(org_id: int) -> list[dict]:
    return q("""SELECT p.*, (SELECT count(*) FROM social_plug_runs r WHERE r.plug_id = p.id
                              AND r.status = 'done') AS fired
                  FROM social_plugs p WHERE p.org_id = %s ORDER BY p.id DESC""", (org_id,))


def runs(org_id: int, limit: int = 30) -> list[dict]:
    return q("""SELECT r.*, p.name AS plug_name, t.platform, t.external_url
                  FROM social_plug_runs r JOIN social_plugs p ON p.id = r.plug_id
                  JOIN social_platform_targets t ON t.id = r.target_id
                 WHERE r.org_id = %s ORDER BY r.id DESC LIMIT %s""", (org_id, limit))


def set_enabled(org_id: int, plug_id: int, enabled: bool) -> None:
    q("UPDATE social_plugs SET enabled = %s WHERE id = %s AND org_id = %s",
      (enabled, plug_id, org_id))


def delete(org_id: int, plug_id: int) -> None:
    q("DELETE FROM social_plugs WHERE id = %s AND org_id = %s", (plug_id, org_id))


def sweep_plugs() -> int:
    """Queue a run for every (plug, post) that has crossed its threshold and not yet fired."""
    queued = 0
    for plug in q("SELECT * FROM social_plugs WHERE enabled"):
        candidates = q("""
            SELECT t.id, t.platform, m.metrics
              FROM social_platform_targets t
              JOIN LATERAL (SELECT metrics FROM social_post_metrics
                             WHERE target_id = t.id AND available
                          ORDER BY collected_at DESC LIMIT 1) m ON true
             WHERE t.org_id = %s AND t.status = 'published'
               AND (%s = '' OR t.platform = %s)
               AND t.published_at > now() - make_interval(days => %s)
               AND NOT EXISTS (SELECT 1 FROM social_plug_runs r
                                WHERE r.plug_id = %s AND r.target_id = t.id)
             LIMIT 200""",
            (plug["org_id"], plug["platform"], plug["platform"], plug["within_days"], plug["id"]))
        for t in candidates:
            if plug["action"] == "repost" and not engage.can("repost", t["platform"]):
                continue
            if plug["action"] == "reply" and not engage.can("reply", t["platform"]):
                continue
            value = metric_value(t["metrics"], plug["metric"])
            if value < plug["threshold"]:
                continue
            run = one("""INSERT INTO social_plug_runs (org_id, plug_id, target_id, value)
                         VALUES (%s,%s,%s,%s) ON CONFLICT (plug_id, target_id) DO NOTHING
                         RETURNING id""", (plug["org_id"], plug["id"], t["id"], value))
            if run:
                jobs.enqueue("social_plug_fire", {"run_id": run["id"]}, org_id=plug["org_id"],
                             idempotency_key=f"plug-run:{run['id']}", max_attempts=3)
                queued += 1
    return queued


def _crosspost(plug: dict, target: dict) -> str:
    from .. import publishing
    creator = one("SELECT id, email, name, role, org_id FROM users WHERE id = %s",
                  (plug["created_by"],))
    if creator is None:
        raise connectors.ConnectorError("The person who made this plug no longer exists.")
    item = one("SELECT * FROM social_content_items WHERE id = %s", (target["item_id"],))
    dests = q("""SELECT id, platform FROM social_destinations
                  WHERE org_id = %s AND id = ANY(%s) AND id <> COALESCE(%s, 0)""",
              (plug["org_id"], list(plug["destination_ids"]), target.get("destination_id")))
    if not dests:
        raise connectors.ConnectorError("None of the plug's destinations are available.")
    creator = {**creator, "org_id": plug["org_id"]}
    created = publishing.create_item(
        org_id=plug["org_id"], creator=creator, title=f"{item['title']} (plug: {plug['name']})",
        body=target.get("body") or item["body"], platforms=[], asset_id=item.get("asset_id"),
        note=f"Created by plug #{plug['id']} after the post reached its threshold.",
        destinations=[{"destination_id": d["id"], "platform": d["platform"]} for d in dests])
    if plug["auto_approve"] and creator.get("role") == "owner":
        try:
            publishing.approve(created["id"], creator, mode="bulk",
                               note=f"Auto-approved by plug #{plug['id']}.")
        except Exception as exc:  # noqa: BLE001 - the item stays in review; say why
            return f"item #{created['id']} created; auto-approve refused: {exc}"
    return f"item #{created['id']} created for {len(dests)} destination(s)"


def fire(run_id: int) -> str:
    run = one("SELECT * FROM social_plug_runs WHERE id = %s", (run_id,))
    if run is None or run["status"] == "done":
        return "nothing to do"
    plug = one("SELECT * FROM social_plugs WHERE id = %s", (run["plug_id"],))
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (run["target_id"],))
    try:
        if plug["action"] == "repost":
            engage.repost(target)
            detail = "reposted"
        elif plug["action"] == "reply":
            sent = engage.reply(target, plug["reply_text"])
            detail = f"replied {sent.get('url') or sent.get('id') or ''}".strip()
        else:
            detail = _crosspost(plug, target)
    except Exception as exc:  # noqa: BLE001 - recorded on the run; a plug never retries blindly
        q("UPDATE social_plug_runs SET status = 'failed', detail = %s WHERE id = %s",
          (str(exc)[:500], run_id))
        return f"failed: {exc}"
    q("UPDATE social_plug_runs SET status = 'done', detail = %s WHERE id = %s",
      (detail[:500], run_id))
    from .. import webhooks
    webhooks.emit(plug["org_id"], "plug.fired", f"plug-run:{run_id}",
                  {"plug_id": plug["id"], "plug": plug["name"], "action": plug["action"],
                   "target_id": target["id"], "platform": target["platform"],
                   "value": run["value"], "detail": detail})
    return detail


@jobs.handler("social_plug_fire")
def fire_job(job: dict) -> dict:
    payload = job["payload"] if isinstance(job["payload"], dict) else {}
    return {"result": fire(int(payload["run_id"]))}
