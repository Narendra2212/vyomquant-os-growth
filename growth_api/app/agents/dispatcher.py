"""Which agent should own a task. Rules first; anything unclear goes to the intake router, whose job
is to read it. Every answer carries the reason, and the reason is stored with the assignment."""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..db import one
from . import definitions, registry


@dataclass(frozen=True, slots=True)
class Choice:
    agent_key: str
    task_type: str
    reason: str


def _usable(org_id: int, key: str) -> bool:
    row = one("SELECT status FROM agent_definitions WHERE org_id = %s AND agent_key = %s",
              (org_id, key))
    return row is not None and row["status"] == "active"


def choose(org_id: int, *, text: str, task_type: str = "", agent_key: str = "") -> Choice:
    router = definitions.ROUTER
    if agent_key:
        if registry.get(org_id, agent_key) is None:
            raise ValueError("No such agent.")
        if not _usable(org_id, agent_key):
            return Choice(router, task_type or "intake",
                          f"{agent_key} was asked for but is not active, so intake owns it.")
        return Choice(agent_key, task_type or _first_type(agent_key), "Named in the request.")
    if task_type:
        key = definitions.TASK_TYPES.get(task_type)
        if key and _usable(org_id, key):
            return Choice(key, task_type, f"Owns the task type {task_type}.")
        why = "is unknown" if key is None else f"belongs to {key}, which is not active"
        return Choice(router, task_type, f"The task type {task_type} {why}.")
    scores = {a.key: _score(a, text) for a in definitions.AGENTS}
    ranked = sorted(((v, k) for k, v in scores.items() if v), reverse=True)
    if not ranked:
        return Choice(router, "intake", "No rule matched the request.")
    best = ranked[0]
    # One shared word is enough only when no other agent shares any.
    if (best[0] < 2 and len(ranked) > 1) or (len(ranked) > 1 and ranked[1][0] == best[0]):
        return Choice(router, "intake", "The request matched no agent clearly.")
    if not _usable(org_id, best[1]):
        return Choice(router, "intake", f"{best[1]} fits best but is not active.")
    words = [w for w in definitions.BY_KEY[best[1]].keywords if _has(w, text)]
    return Choice(best[1], _first_type(best[1]), "Matched: " + ", ".join(words[:4]) + ".")


def _has(word: str, text: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(word)}s?(?!\w)", text, re.I) is not None


def _score(agent: definitions.Agent, text: str) -> int:
    """One point a word, so a two-word phrase outweighs a single shared word."""
    return sum(len(w.split()) for w in agent.keywords if _has(w, text))


def _first_type(key: str) -> str:
    agent = definitions.BY_KEY.get(key)
    return agent.task_types[0] if agent else "intake"
