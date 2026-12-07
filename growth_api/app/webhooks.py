"""Outbound webhooks: tell another system when something happens here.

EVENTS
    post.published    a destination's post went live (one per destination)
    post.failed       a destination's post failed
    comment.received  a new comment arrived in the inbox
    plug.fired        a plug acted on a post
    webhook.test      sent from the API & webhooks page

DELIVERY
    POST <url>  with a JSON body {"id", "event", "created_at", "data"} and the headers
        X-VQ-Event       the event name
        X-VQ-Delivery    the delivery id (stable across retries; dedupe on it)
        X-VQ-Signature   t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>" with the secret>
    A 2xx answer is a delivery. Anything else is retried with backoff by the job queue, up to
    eight attempts, and then recorded as failed on the page.

SAFETY
    Only https URLs on public addresses are accepted, and the address is checked again at every
    delivery, so a hostname that later resolves to a private network address (DNS rebinding) is
    refused rather than called. The signing secret is stored encrypted and shown once.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from . import crypto, jobs
from .db import one, q

log = logging.getLogger(__name__)

EVENTS = ("post.published", "post.failed", "comment.received", "plug.fired", "webhook.test")
MAX_ATTEMPTS = 8
TIMEOUT_SECONDS = 10


class WebhookError(ValueError):
    pass


def check_url(url: str) -> str:
    """The URL if it is https on a public address, else WebhookError with the reason."""
    url = (url or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise WebhookError("A webhook URL must start with https:// and name a host.")
    if parsed.username or parsed.password:
        raise WebhookError("Put credentials in the signature check, not in the URL.")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise WebhookError(f"{parsed.hostname} does not resolve.") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise WebhookError(f"{parsed.hostname} resolves to a private address ({ip}); "
                               "webhooks only go to public servers.")
    return url


def create_endpoint(org_id: int, url: str, events: list[str], user) -> tuple[dict, str]:
    """Store an endpoint. Returns (row, secret); the secret is shown to the user once."""
    url = check_url(url)
    events = [e for e in dict.fromkeys(events) if e in EVENTS]
    secret = "whsec_" + secrets.token_urlsafe(32)
    row = one("""INSERT INTO webhook_endpoints (org_id, url, secret_ciphertext, events, created_by)
                 VALUES (%s,%s,%s,%s,%s) RETURNING *""",
              (org_id, url, crypto.encrypt(secret), events, (user or {}).get("id")))
    return row, secret


def endpoints(org_id: int) -> list[dict]:
    return q("SELECT * FROM webhook_endpoints WHERE org_id = %s ORDER BY id", (org_id,))


def delete_endpoint(org_id: int, endpoint_id: int) -> None:
    q("DELETE FROM webhook_endpoints WHERE id = %s AND org_id = %s", (endpoint_id, org_id))


def recent_deliveries(org_id: int, limit: int = 30) -> list[dict]:
    return q("""SELECT d.*, e.url FROM webhook_deliveries d
                  JOIN webhook_endpoints e ON e.id = d.endpoint_id
                 WHERE d.org_id = %s ORDER BY d.id DESC LIMIT %s""", (org_id, limit))


def emit(org_id: int, event: str, key: str, data: dict) -> int:
    """Queue `event` for every endpoint of the organisation that wants it. Returns how many.

    `key` names what happened ("target:42"), so emitting the same thing twice delivers once.
    """
    if event not in EVENTS:
        raise ValueError(f"unknown webhook event {event}")
    queued = 0
    for ep in q("""SELECT id FROM webhook_endpoints
                    WHERE org_id = %s AND enabled AND (events = '{}' OR %s = ANY(events))""",
                (org_id, event)):
        body = {"event": event, "created_at": datetime.now(timezone.utc).isoformat(),
                "data": data}
        row = one("""INSERT INTO webhook_deliveries (org_id, endpoint_id, event, event_key, payload)
                     VALUES (%s,%s,%s,%s,%s)
                     ON CONFLICT (endpoint_id, event_key) DO NOTHING RETURNING id""",
                  (org_id, ep["id"], event, f"{event}:{key}", json.dumps(body, default=str)))
        if row:
            jobs.enqueue("webhook_deliver", {"delivery_id": row["id"]}, org_id=org_id,
                         idempotency_key=f"webhook:{row['id']}", max_attempts=MAX_ATTEMPTS)
            queued += 1
    return queued


def sign(secret: str, body: bytes, ts: int | None = None) -> str:
    ts = int(ts if ts is not None else time.time())
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify_signature(secret: str, body: bytes, header: str, tolerance: int = 300) -> bool:
    """For receivers (and tests): check an X-VQ-Signature header."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs(time.time() - ts) > tolerance:
        return False
    return hmac.compare_digest(sign(secret, body, ts), header)


def _post(url: str, body: bytes, headers: dict) -> int:
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


@jobs.handler("webhook_deliver")
def deliver_job(job: dict) -> dict:
    payload = job["payload"] if isinstance(job["payload"], dict) else json.loads(job["payload"])
    d = one("""SELECT d.*, e.url, e.secret_ciphertext, e.enabled FROM webhook_deliveries d
                 JOIN webhook_endpoints e ON e.id = d.endpoint_id WHERE d.id = %s""",
            (payload["delivery_id"],))
    if d is None or d["status"] == "delivered" or not d["enabled"]:
        return {"skipped": True}
    body = json.dumps({"id": f"dlv_{d['id']}", **d["payload"]}, default=str).encode()
    last = job.get("attempts", 0) >= job.get("max_attempts", MAX_ATTEMPTS)
    try:
        check_url(d["url"])
        secret = crypto.decrypt(d["secret_ciphertext"])
        code = _post(d["url"], body, {
            "Content-Type": "application/json", "User-Agent": "VyomQuant-Webhooks/1",
            "X-VQ-Event": d["event"], "X-VQ-Delivery": f"dlv_{d['id']}",
            "X-VQ-Signature": sign(secret, body)})
    except Exception as exc:  # noqa: BLE001 - recorded on the row, then retried by the queue
        q("""UPDATE webhook_deliveries SET attempts = attempts + 1, last_error = %s,
                    status = %s WHERE id = %s""",
          (str(exc)[:300], "failed" if last else "pending", d["id"]))
        raise
    if 200 <= code < 300:
        q("""UPDATE webhook_deliveries SET status = 'delivered', attempts = attempts + 1,
                    response_code = %s, delivered_at = now(), last_error = '' WHERE id = %s""",
          (code, d["id"]))
        return {"delivered": True, "code": code}
    q("""UPDATE webhook_deliveries SET attempts = attempts + 1, response_code = %s,
                last_error = %s, status = %s WHERE id = %s""",
      (code, f"HTTP {code}", "failed" if last else "pending", d["id"]))
    raise RuntimeError(f"webhook answered HTTP {code}")


def _target_data(t: dict) -> dict:
    return {"target_id": t["id"], "post_id": t["item_id"], "platform": t["platform"],
            "destination_id": t.get("destination_id"), "status": t["status"],
            "external_post_id": t.get("external_post_id"), "url": t.get("external_url"),
            "published_at": t.get("published_at"), "error": t.get("last_error") or ""}


def sweep_events() -> int:
    """Turn publishing outcomes into post.published / post.failed events.

    Reads the targets each organisation's cursor has not seen yet, so the publishing code needs
    no hook: whatever path published a post, the event follows within one tick.
    """
    sent = 0
    for org in q("SELECT DISTINCT org_id FROM webhook_endpoints WHERE enabled"):
        org_id = org["org_id"]
        cur = one("""INSERT INTO webhook_cursors (org_id) VALUES (%s)
                     ON CONFLICT (org_id) DO UPDATE SET org_id = EXCLUDED.org_id
                     RETURNING read_until, now() AS now""", (org_id,))
        rows = q("""SELECT * FROM social_platform_targets
                     WHERE org_id = %s AND updated_at > %s AND updated_at <= %s
                       AND status IN ('published', 'failed')
                     ORDER BY updated_at LIMIT 500""", (org_id, cur["read_until"], cur["now"]))
        for t in rows:
            event = "post.published" if t["status"] == "published" else "post.failed"
            sent += emit(org_id, event, f"target:{t['id']}:{t['status']}", _target_data(t))
        until = rows[-1]["updated_at"] if len(rows) == 500 else cur["now"]
        q("UPDATE webhook_cursors SET read_until = %s WHERE org_id = %s", (until, org_id))
    return sent
