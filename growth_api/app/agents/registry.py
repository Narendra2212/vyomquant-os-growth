"""Agent definitions in the database: seeding, versions, and changes made by people.

`seed` is safe on every start. It inserts what is missing and refreshes only rows nobody has changed.
A person's edit sets `customised`, and from then on a deploy never touches that row; the new shipped
version is reported as available instead.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from ..auth import audit
from ..db import one, q, tone, tq, tx
from . import definitions, schemas, tool_registry

log = logging.getLogger(__name__)
#: What a person may change, with the schema of each part.
EDITABLE = schemas.obj(
    (), status=schemas.s(enum=("active", "paused", "retired")), autonomy=schemas.i(low=0, high=3),
    tools=schemas.arr(schemas.s(max=60, min=3), max=80, min=1),
    tier=schemas.s(enum=("fast", "balanced", "reasoning", "independent_review")),
    providers=schemas.arr(schemas.s(enum=("anthropic", "xai")), max=2, min=1),
    system_prompt=schemas.s(max=12_000, min=100),
    limits=schemas.obj((), steps=schemas.i(low=1, high=100), tool_calls=schemas.i(low=1, high=100),
                       timeout_seconds=schemas.i(low=10, high=600),
                       output_tokens=schemas.i(low=500, high=16_000),
                       usd=schemas.n(low=0, high=100), daily_usd=schemas.n(low=0, high=1000),
                       attempts=schemas.i(low=1, high=10), concurrency=schemas.i(low=1, high=20)),
    note=schemas.s(max=500))


class RegistryError(ValueError):
    pass


def _hash(agent: definitions.Agent) -> str:
    return schemas.digest({"name": agent.name, "department": agent.department,
                           "mission": agent.mission, "autonomy": agent.autonomy,
                           "config": agent.config(), "prompt": agent.prompt()})


def prompt_hash(prompt: str) -> str:
    return schemas.digest([definitions.shared_rules(), prompt])


def seed(org_id: int = 1) -> dict[str, int]:
    """Bring one organisation's definitions up to date. Returns counts of what changed."""
    found = definitions.problems()
    if found:
        raise RegistryError("Shipped agent definitions are invalid: " + "; ".join(found))
    added = updated = kept = 0
    with tx() as c:
        tq(c, "SELECT pg_advisory_xact_lock(hashtext('agent_registry'), %s::int)", (org_id,))
        rows = {r["agent_key"]: r for r in tq(
            c, "SELECT * FROM agent_definitions WHERE org_id = %s", (org_id,))}
        for agent in definitions.AGENTS:
            row, mark = rows.get(agent.key), _hash(agent)
            if row is not None and (row["customised"] or row["seed_hash"] == mark):
                kept += 1
                continue
            version = row["version"] + 1 if row else 1
            row = tone(c, """INSERT INTO agent_definitions (org_id, agent_key, name, department,
                               mission, autonomy, config, prompt_hash, seed_hash, version)
                             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                             ON CONFLICT (org_id, agent_key) DO UPDATE SET name = EXCLUDED.name,
                               department = EXCLUDED.department, mission = EXCLUDED.mission,
                               autonomy = EXCLUDED.autonomy, config = EXCLUDED.config,
                               prompt_hash = EXCLUDED.prompt_hash, seed_hash = EXCLUDED.seed_hash,
                               version = EXCLUDED.version, updated_at = now()
                             RETURNING *""",
                       (org_id, agent.key, agent.name, agent.department, agent.mission,
                        agent.autonomy, json.dumps(agent.config()), prompt_hash(agent.prompt()),
                        mark, version))
            _version(c, row, agent.prompt(), "Shipped with the code", None)
            added, updated = added + (version == 1), updated + (version > 1)
    return {"added": added, "updated": updated, "unchanged": kept}


def _version(c, row: dict, prompt: str, note: str, user_id: int | None) -> None:
    tq(c, """INSERT INTO agent_definition_versions (definition_id, version, config, system_prompt,
                                                    prompt_hash, note, created_by)
             VALUES (%s,%s,%s,%s,%s,%s,%s)""",
       (row["id"], row["version"], json.dumps(row["config"]), prompt, row["prompt_hash"], note,
        user_id))


def get(org_id: int, key: str) -> dict[str, Any] | None:
    return one("SELECT * FROM agent_definitions WHERE org_id = %s AND agent_key = %s", (org_id, key))


def listing(org_id: int, *, department: str = "", status: str = "", search: str = "") -> list[dict]:
    return q("""SELECT d.*,
                  (SELECT count(*) FROM agent_instances i JOIN agent_tasks a ON a.task_id = i.task_id
                    WHERE i.org_id = d.org_id AND i.agent_key = d.agent_key AND i.is_current
                      AND a.finished_at IS NULL) AS open_instances,
                  (SELECT count(*) FROM agent_runs r JOIN agent_instances i ON i.id = r.instance_id
                    WHERE i.org_id = d.org_id AND i.agent_key = d.agent_key
                      AND r.status = 'running') AS running,
                  (SELECT max(created_at) FROM agent_instances i WHERE i.org_id = d.org_id
                      AND i.agent_key = d.agent_key) AS last_used_at
                FROM agent_definitions d
                WHERE d.org_id = %s AND (%s = '' OR d.department = %s) AND (%s = '' OR d.status = %s)
                  AND (%s = '' OR d.name ILIKE %s OR d.mission ILIKE %s OR d.agent_key ILIKE %s)
                ORDER BY d.department, d.id""",
             (org_id, department, department, status, status, search,
              *[f"%{search.replace('%', '').replace('_', ' ') if search else ''}%"] * 2,
              f"%{search.replace('%', '')}%"))


def prompt_for(definition_id: int, version: int) -> str:
    row = one("""SELECT system_prompt FROM agent_definition_versions
                 WHERE definition_id = %s AND version = %s""", (definition_id, version))
    if row is None:
        raise RegistryError("That version of the instructions does not exist.")
    return row["system_prompt"]


def versions(definition_id: int) -> list[dict]:
    return q("""SELECT v.version, v.note, v.prompt_hash, v.created_at, u.name AS author
                FROM agent_definition_versions v LEFT JOIN users u ON u.id = v.created_by
                WHERE definition_id = %s ORDER BY version DESC""", (definition_id,))


def newer_shipped(row: dict) -> bool:
    agent = definitions.BY_KEY.get(row["agent_key"])
    return bool(agent and row["customised"] and row["seed_hash"] != _hash(agent))


def update(org_id: int, key: str, user: dict, changes: dict[str, Any], *,
           expected_version: int | None = None) -> dict:
    """A signed-in person's change. Each change but pausing makes a new version."""
    try:
        schemas.validate(changes, EDITABLE)
    except schemas.SchemaError as exc:
        raise RegistryError(str(exc)) from None
    note = changes.get("note", "")
    with tx() as c:
        row = tone(c, """SELECT * FROM agent_definitions WHERE org_id = %s AND agent_key = %s
                         FOR UPDATE""", (org_id, key))
        if row is None:
            raise RegistryError("No such agent.")
        if expected_version is not None and expected_version != row["version"]:
            raise RegistryError("Someone changed this agent since you opened it. Reload the page.")
        config = json.loads(json.dumps(row["config"]))
        prompt = prompt_for(row["id"], row["version"])
        autonomy = changes.get("autonomy", row["autonomy"])
        if "tools" in changes:
            config["tools"] = sorted(set(changes["tools"]))
        if "tier" in changes:
            config["model_policy"]["tier"] = changes["tier"]
        if "providers" in changes:
            config["model_policy"]["providers"] = changes["providers"]
        config["limits"].update(changes.get("limits", {}))
        prompt = changes.get("system_prompt", prompt).strip()
        _check(row, config, autonomy)
        behaviour = set(changes) - {"status", "note"}
        if "status" in changes:
            if key == definitions.ROUTER and changes["status"] != "active":
                raise RegistryError("The intake router owns unassigned work, so it stays active.")
            row = tone(c, """UPDATE agent_definitions SET status = %s, updated_at = now()
                             WHERE id = %s RETURNING *""", (changes["status"], row["id"]))
        if behaviour:
            row = tone(c, """UPDATE agent_definitions SET autonomy = %s, config = %s, prompt_hash = %s,
                                    version = version + 1, customised = true, updated_at = now()
                             WHERE id = %s RETURNING *""",
                       (autonomy, json.dumps(config), prompt_hash(prompt), row["id"]))
            _version(c, row, prompt, note or "Changed by a person", user["id"])
            policy = tone(c, """SELECT max(version) AS v FROM agent_policy_versions
                                WHERE org_id = %s""", (org_id,))["v"] or 0
            tq(c, """INSERT INTO agent_policy_versions (org_id, version, policy, note, created_by)
                     VALUES (%s,%s,%s,%s,%s)""",
               (org_id, policy + 1, json.dumps({"agent": key, "version": row["version"],
                                                "changed": sorted(behaviour)}), note, user["id"]))
    audit("agent_definition_changed", key, f"{sorted(changes)} {note}", user=user)
    return row


def _check(row: dict, config: dict, autonomy: int) -> None:
    tools = tool_registry.all_tools()
    for key in config["tools"]:
        tool = tools.get(key)
        if tool is None:
            raise RegistryError(f"There is no tool called {key}.")
        if tool.mutates and autonomy < tool.min_autonomy:
            raise RegistryError(f"{key} needs autonomy level {tool.min_autonomy}.")
        if row["department"] == "trading_operations" and tool.mutates and tool.external:
            raise RegistryError("Trading operations agents are read-only.")
    for needed in ("company.submit_result", "company.request_human"):
        if needed not in config["tools"]:
            raise RegistryError(f"{needed} cannot be removed: a run could not end without it.")
    if row["department"] == "trading_operations" and autonomy > 0:
        raise RegistryError("Trading operations agents stay at autonomy level 0.")
