"""Checking a result before the task may complete.

First, facts code can settle: is each criterion answered, does each piece of evidence point to a tool
call that really succeeded, did every child finish, is any outside action unaccounted for. Then, for
work that needs judgement or carries risk, a different agent reviews it, on a different provider where
one is available. The producer never reviews itself; the database refuses such a row too.
"""
from __future__ import annotations

import json
from typing import Any

from ..db import one, q
from . import definitions, lifecycle, model_router, privacy, registry, schemas
from .providers import ProviderError

REVIEW_TOOL = {
    "name": "review__verdict",
    "description": "Give your verdict on the result. Call this once.",
    "schema": schemas.obj(
        ("verdict", "problems", "note"),
        verdict=schemas.s("pass only if the evidence supports the result and every criterion marked "
                          "met is met", enum=("pass", "fail", "inconclusive")),
        problems=schemas.arr(schemas.s(max=500, min=3), max=10,
                             description="What is wrong, one entry each. Empty when it passes."),
        note=schemas.s(max=1000)),
}


def _norm(text: str) -> str:
    return text.strip().strip("`").replace("__", ".", 1).split("(")[0].split(" ")[0].lower()


def check(task: dict, run: dict, outcome: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic checks: [{"check", "ok", "detail"}]."""
    out: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        out.append({"check": name, "ok": ok, "detail": detail})

    try:
        from .tools.company import RESULT_SCHEMA
        schemas.validate(outcome, RESULT_SCHEMA)
        add("The result has the required shape", True)
    except schemas.SchemaError as exc:
        add("The result has the required shape", False, str(exc))
        return out
    allowed, flags = task["decision_flags"], outcome.get("flags", [])
    if allowed and outcome["status"] == "completed":
        add("The decision flags are set", bool(flags) and set(flags) <= set(allowed),
            f"Set `flags` to one or more of: {', '.join(allowed)}")
    wanted = task["acceptance"]
    add("Every acceptance criterion is answered", len(outcome["criteria"]) >= len(wanted),
        f"{len(outcome['criteria'])} of {len(wanted)} answered")
    if outcome["status"] == "completed":
        unmet = [c["criterion"] for c in outcome["criteria"] if not c["met"]]
        add("A completed result meets every criterion", not unmet,
            f"Not met: {unmet[0]}. Report it as partial." if unmet else "")
    calls = {r["tool_key"] for r in q("""SELECT DISTINCT tool_key FROM agent_tool_calls
                                         WHERE task_id = %s AND status = 'ok'""", (task["task_id"],))}
    calls -= {"company.submit_result"}
    kids = {str(r["task_id"]): r["state"] for r in q(
        "SELECT task_id, state FROM agent_tasks WHERE parent_task_id = %s", (task["task_id"],))}
    docs = {str(r["id"]) for r in q("SELECT id FROM agent_artifacts WHERE task_id = %s",
                                    (task["task_id"],))}
    bad, real = [], 0
    for item in outcome["evidence"]:
        ref = item["reference"]
        if item["kind"] == "tool_result":
            ok = _norm(ref) in calls
        elif item["kind"] == "child_task":
            ok = ref.split(":")[-1].strip(" #") in kids
        elif item["kind"] == "document":
            ok = ref.split(":")[-1].strip(" #") in docs
        else:
            continue
        real += ok
        if not ok:
            bad.append(ref)
    add("Evidence refers to work that really happened", not bad,
        f"No successful call or record for: {', '.join(bad[:3])}" if bad else "")
    if outcome["status"] == "completed":
        add("The result rests on at least one checkable piece of evidence", real > 0,
            "" if real else "Cite a tool result, a child task or a document")
    facts = [s["text"][:80] for s in outcome["statements"] if s["kind"] == "fact"
             and not s["source"].strip()]
    add("Every fact names a source", not facts, f"No source for: {facts[0]}" if facts else "")
    unfinished = [k for k, state in kids.items() if state not in lifecycle.TERMINAL]
    add("Every child task has ended", not unfinished,
        f"Still open: #{', #'.join(unfinished)}" if unfinished else "")
    failed = [k for k, state in kids.items() if state in ("failed", "expired")]
    if outcome["status"] == "completed" and failed and task["execution_mode"] == "model":
        add("A completed result has no failed child task", False,
            f"#{', #'.join(failed)} failed. Report the result as partial.")
    open_calls = one("""SELECT count(*) AS n FROM agent_tool_calls WHERE task_id = %s AND mutates
                        AND status IN ('unknown', 'started', 'awaiting_approval')""",
                     (task["task_id"],))["n"]
    add("No outside action is unaccounted for", open_calls == 0,
        f"{open_calls} action(s) have an unknown outcome" if open_calls else "")
    return out


def reviewer_for(definition: dict) -> str:
    key = definitions.REVIEWERS.get(definition["department"], definitions.DEFAULT_REVIEWER)
    if key == definition["agent_key"]:
        key = (definitions.DEFAULT_REVIEWER if key != definitions.DEFAULT_REVIEWER
               else "independent_code_reviewer")
    return key


def needs_review(task: dict, definition: dict) -> bool:
    return task["execution_mode"] == "model" and (
        definition["config"]["independent_review"] or task["risk"] in ("high", "critical"))


def review(task: dict, run: dict, definition: dict, outcome: dict[str, Any]) -> dict[str, Any]:
    """An independent model review. Unavailable or unreadable is inconclusive, never a pass."""
    reviewer = registry.get(task["org_id"], reviewer_for(definition))
    if reviewer is None or reviewer["status"] != "active":
        return {"verdict": "inconclusive", "problems": ["No independent reviewer is active."],
                "evaluator": reviewer_for(definition)}
    evidence = q("""SELECT tool_key, args, status, result FROM agent_tool_calls
                    WHERE task_id = %s AND tool_key NOT IN ('company.submit_result')
                    ORDER BY id LIMIT 60""", (task["task_id"],))
    packet = json.dumps({
        "objective": task["objective"], "acceptance": task["acceptance"], "result": outcome,
        "documents": [dict(r) for r in q("""SELECT kind, title, left(body, 8000) AS body
                                            FROM agent_artifacts WHERE task_id = %s""",
                                         (task["task_id"],))],
        "recorded_tool_calls": [{**dict(e), "result": json.dumps(e["result"], default=str)[:4000]}
                                for e in evidence]}, default=str, ensure_ascii=False)
    clean, hits = privacy.redact_text(packet)
    system = (definitions.shared_rules() + "\n\n"
              + registry.prompt_for(reviewer["id"], reviewer["version"])
              + "\n\nYou are reviewing another agent's finished work. You have no tools but "
                "`review__verdict`. Judge only what is in the packet. Call `review__verdict` once.")
    try:
        response, _ = model_router.complete(
            org_id=task["org_id"], definition=reviewer, run=run, task=task, system=system,
            messages=[{"role": "user", "text": privacy.fence("work under review", clean)}],
            tools=[REVIEW_TOOL], data_class=task["data_class"], purpose="independent_review",
            tier="independent_review", redactions=hits, avoid=run["provider"],
            max_output_tokens=4000)
    except ProviderError as exc:
        return {"verdict": "inconclusive", "problems": [f"The review could not run: {exc}"],
                "evaluator": reviewer["agent_key"]}
    for call in response.tool_calls:
        if call.name == REVIEW_TOOL["name"]:
            try:
                schemas.validate(call.args, REVIEW_TOOL["schema"])
            except schemas.SchemaError:
                break
            return {**call.args, "evaluator": reviewer["agent_key"]}
    return {"verdict": "inconclusive", "problems": ["The reviewer gave no readable verdict."],
            "evaluator": reviewer["agent_key"]}


def record(task: dict, run: dict, definition: dict, evaluator: str, verdict: str, checks: list,
           note: str = "") -> None:
    passed = sum(1 for c in checks if c.get("ok"))
    one("""INSERT INTO agent_evaluations (org_id, run_id, task_id, agent_key, evaluator, verdict,
                                          score, checks, note)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (task["org_id"], run["id"], task["task_id"], definition["agent_key"], evaluator, verdict,
         round(100 * passed / len(checks), 2) if checks else None, json.dumps(checks),
         privacy.redact_text(note)[0][:2000]))


def verify(task: dict, run: dict, definition: dict, outcome: dict[str, Any]) -> dict[str, Any]:
    """{"verdict": pass | fail | inconclusive, "problems": [...], "checks": [...], "evaluator"}"""
    checks = check(task, run, outcome)
    problems = [f"{c['check']}: {c['detail']}".rstrip(": ") for c in checks if not c["ok"]]
    verdict = "fail" if problems else "pass"
    record(task, run, definition, "deterministic", verdict, checks, "; ".join(problems))
    found = {"verdict": verdict, "problems": problems, "checks": checks, "evaluator": "deterministic"}
    if problems or not needs_review(task, definition):
        return found
    second = review(task, run, definition, outcome)
    record(task, run, definition, second["evaluator"], second["verdict"],
           [{"check": p, "ok": False, "detail": ""} for p in second["problems"]],
           second.get("note", ""))
    return {**found, "verdict": second["verdict"], "problems": second["problems"],
            "evaluator": second["evaluator"], "note": second.get("note", "")}
