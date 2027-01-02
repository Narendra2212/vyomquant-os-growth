"""Things that start a workflow without anybody asking: recorded differences, verified breaking news,
and events from the SaaS feed. Each has a dedupe key that limits how often it can fire."""
from __future__ import annotations

from datetime import datetime

from ...db import one
from . import _try


def check(org_id: int, now: datetime) -> int:
    from ...orgs import DEFAULT_ORG_ID

    started = 0
    day = f"{now:%Y-%m-%d}"
    if org_id == DEFAULT_ORG_ID:
        row = one("""SELECT count(*) AS n FROM reconciliation_divergences WHERE resolved_at IS NULL
                     AND observed_at > now() - interval '24 hours'
                     AND measure NOT LIKE 'delivery_lag%%'""")
        if row["n"]:
            started += _try(org_id, "payment_discrepancy", {"days": 7}, trigger="alert",
                            dedupe_key=f"divergence:{day}")
    story = one("""SELECT id FROM crypto_news_stories WHERE org_id = %s AND status = 'active'
                   AND verified AND breaking AND first_seen_at > now() - interval '12 hours'
                   ORDER BY relevance_score DESC NULLS LAST, id LIMIT 1""", (org_id,))
    if story:
        started += _try(org_id, "crypto_news_campaign", {"story_id": story["id"]}, trigger="event",
                        dedupe_key=f"story-of:{day}", entity=("crypto_story", str(story["id"])))
    return started


def from_saas(org_id: int, event: dict) -> int:
    """Start what a SaaS event calls for. Called once per event id; a repeat starts nothing."""
    kind, data, day = event["type"], event["data"], event["occurred_at"][:10]
    if kind == "support_ticket.created":
        return _try(org_id, "customer_defect", {"ticket_id": data["ticket_id"]}, trigger="event",
                    dedupe_key=f"ticket:{data['ticket_id']}",
                    entity=("support_ticket", data["ticket_id"]))
    if kind == "deployment.failed" and data.get("environment") == "live":
        # One incident a day per exchange: a broken exchange fails hundreds of deployments at once.
        exchange = str(data.get("exchange") or "unknown")
        return _try(org_id, "trading_incident",
                    {"what": "A live strategy deployment failed.", "exchange": exchange,
                     "since": event["occurred_at"]}, trigger="event",
                    dedupe_key=f"deployment-failed:{exchange}:{day}", entity=("exchange", exchange))
    if kind == "payment_event.stuck":
        return _try(org_id, "payment_discrepancy", {"days": 7}, trigger="event",
                    dedupe_key=f"divergence:{day}")
    return 0
