"""Pull the SaaS event feed: signed, cursor-based, at least once.

Events name records, not people: ids, types and states. Each page is handled before the cursor moves,
and every reaction is deduplicated by event, so a crash between the two repeats harmlessly.
"""
from __future__ import annotations

import logging
import re

from .. import orgs
from ..db import one, q
from . import config
from .tool_registry import ToolFailure
from .tools import saas_client
from .workflows import triggers

log = logging.getLogger(__name__)
NAME = "saas-v1"
MAX_PAGES = 5
_ID = re.compile(r"[\w:.-]{8,200}")


def pull() -> dict:
    if not (config.runtime_enabled() and config.flag("AGENT_SCHEDULES_ENABLED")
            and saas_client.configured()):
        return {"skipped": True}
    row = one("""INSERT INTO agent_feed_cursors (name) VALUES (%s)
                 ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING *""", (NAME,))
    cursor, seen, started, rejected = row["cursor"], 0, 0, 0
    try:
        for _ in range(MAX_PAGES):
            reply = saas_client.request("/events", {"after": cursor, "limit": 100})
            events = reply["data"]["events"]
            for event in events:
                if not valid(event):
                    rejected += 1
                    log.warning("the SaaS feed sent an event this version cannot read")
                    continue
                seen += 1
                started += triggers.from_saas(orgs.DEFAULT_ORG_ID, event)
            moved = str(reply["data"]["cursor"] or cursor)
            stop = not reply["data"].get("more") or moved == cursor
            cursor = moved
            q("""UPDATE agent_feed_cursors SET cursor = %s, last_ok_at = now(), last_error = NULL,
                        updated_at = now() WHERE name = %s""", (cursor, NAME))
            if stop:
                break
    except (ToolFailure, KeyError, TypeError) as exc:
        reason = exc.code if isinstance(exc, ToolFailure) else "bad_response"
        q("UPDATE agent_feed_cursors SET last_error = %s, updated_at = now() WHERE name = %s",
          (reason, NAME))
        return {"events": seen, "started": started, "error": reason}
    return {"events": seen, "started": started, "rejected": rejected}


def valid(event: object) -> bool:
    return (isinstance(event, dict) and isinstance(event.get("data"), dict)
            and event.get("version") == 1 and isinstance(event.get("type"), str)
            and isinstance(event.get("occurred_at"), str) and len(event["occurred_at"]) >= 10
            and isinstance(event.get("id"), str) and _ID.fullmatch(event["id"]) is not None
            and (event["type"] != "support_ticket.created"
                 or isinstance(event["data"].get("ticket_id"), str)))
