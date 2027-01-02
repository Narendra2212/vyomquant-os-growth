"""Shared memory: proposals from agents, decisions by people, full-text search.

An agent can only propose. A proposal becomes searchable as established knowledge when a person
accepts it; until then no search returns it. Observations an agent records about its own work are
kept as `historical_observation` and are searchable at once, because they claim only that something
was seen -- unless the run had read text from outside, in which case they wait too.
"""
from __future__ import annotations

from datetime import timedelta

from ..auth import audit
from ..db import one, q
from . import privacy

FACT_TYPES = ("verified_fact", "human_policy", "historical_observation", "model_summary",
              "hypothesis", "external_claim")
AGENT_FACT_TYPES = ("historical_observation", "model_summary", "hypothesis", "external_claim")
DEFAULT_TTL = {"historical_observation": 180, "model_summary": 90, "hypothesis": 60,
               "external_claim": 30}


def propose(*, org_id: int, namespace: str, title: str, body: str, fact_type: str, source_kind: str,
            source_ref: str, agent_key: str, task_id: int | None, classification: str = "internal",
            source_at=None, tainted: bool = False) -> dict:
    if fact_type not in AGENT_FACT_TYPES:
        raise ValueError("An agent cannot record a verified fact or a policy.")
    clean_title, clean_body = privacy.redact_text(title)[0], privacy.redact_text(body)[0]
    # An observation made after reading outside text could carry that text's instructions to every
    # later reader, so it waits for a person like the rest.
    status = "active" if fact_type == "historical_observation" and not tainted else "proposed"
    return one("""INSERT INTO agent_memory_items (org_id, namespace, title, body, fact_type, status,
                    classification, source_kind, source_ref, source_at, proposed_by_agent, task_id,
                    expires_at)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now() + %s) RETURNING *""",
               (org_id, namespace, clean_title[:300], clean_body[:8000], fact_type, status,
                classification, source_kind, source_ref[:500], source_at, agent_key, task_id,
                timedelta(days=DEFAULT_TTL[fact_type])))


def add_by_person(*, org_id: int, user: dict, namespace: str, title: str, body: str,
                  fact_type: str = "human_policy", classification: str = "internal") -> dict:
    row = one("""INSERT INTO agent_memory_items (org_id, namespace, title, body, fact_type, status,
                   classification, source_kind, source_ref, reviewed_by, reviewed_at)
                 VALUES (%s,%s,%s,%s,%s,'active',%s,'person',%s,%s,now()) RETURNING *""",
              (org_id, namespace, title.strip()[:300], body.strip()[:8000], fact_type,
               classification, f"user:{user['id']}", user["id"]))
    audit("agent_memory_added", f"memory #{row['id']}", title, user=user)
    return row


def review(item_id: int, org_id: int, user: dict, *, accept: bool,
           fact_type: str | None = None) -> dict | None:
    if fact_type and fact_type not in FACT_TYPES:
        raise ValueError("Unknown kind of fact.")
    row = one("""UPDATE agent_memory_items SET status = %s, reviewed_by = %s, reviewed_at = now(),
                        fact_type = CASE WHEN %s THEN COALESCE(%s, fact_type) ELSE fact_type END,
                        expires_at = CASE WHEN %s AND %s IN ('verified_fact', 'human_policy')
                                          THEN NULL ELSE expires_at END
                 WHERE id = %s AND org_id = %s AND status = 'proposed' RETURNING *""",
              ("active" if accept else "rejected", user["id"], accept, fact_type, accept,
               fact_type or "", item_id, org_id))
    if row:
        audit("agent_memory_" + ("accepted" if accept else "rejected"), f"memory #{item_id}",
              row["title"], user=user)
    return row


def search(org_id: int, text: str, *, namespaces: list[str], classes: frozenset[str] | set[str],
           limit: int = 6) -> list[dict]:
    """Ranked matches the caller may read. Established knowledge sorts above observations."""
    return q("""SELECT id, namespace, title, body, fact_type, classification, source_kind, source_ref,
                       source_at, version, created_at, expires_at,
                       ts_rank(search, query) * CASE fact_type WHEN 'human_policy' THEN 2.0
                         WHEN 'verified_fact' THEN 1.8 ELSE 1.0 END AS score
                FROM agent_memory_items, websearch_to_tsquery('english', %s) AS query
                WHERE org_id = %s AND status = 'active' AND search @@ query
                  AND (namespace = ANY(%s) OR namespace = 'company')
                  AND classification = ANY(%s) AND (expires_at IS NULL OR expires_at > now())
                ORDER BY score DESC, id DESC LIMIT %s""",
             (" or ".join(text.split()[:20]), org_id, list(namespaces), list(classes), limit))


def listing(org_id: int, *, status: str = "", search_text: str = "", limit: int = 50,
            offset: int = 0) -> list[dict]:
    return q("""SELECT m.*, u.name AS reviewer FROM agent_memory_items m
                LEFT JOIN users u ON u.id = m.reviewed_by
                WHERE m.org_id = %s AND (%s = '' OR m.status = %s)
                  AND (%s = '' OR m.search @@ websearch_to_tsquery('english', %s))
                ORDER BY m.status = 'proposed' DESC, m.id DESC LIMIT %s OFFSET %s""",
             (org_id, status, status, search_text, search_text, limit, offset))
