"""Runs one tool call: validate, decide, record, execute, check, redact, record.

A call is identified by (run, call_ref), so replaying a turn after a crash or an approval returns the
recorded outcome. A mutation also carries an idempotency key that is unique across attempts.
"""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

import psycopg

from ..db import one, q
from . import approvals, config, policy_engine, privacy, schemas
from .tool_registry import Context, Tool, ToolFailure, get

log = logging.getLogger(__name__)
#: Shared and bounded: a handler that outlives its timeout holds a slot until it returns.
_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="agent-tool")


@dataclass(frozen=True, slots=True)
class Outcome:
    status: str                       # ok | error | denied | invalid | waiting | unknown
    content: str
    result: dict[str, Any] | None = None
    code: str = ""

    @property
    def is_error(self) -> bool:
        return self.status != "ok"


def _stored(row: dict) -> Outcome:
    if row["status"] == "ok":
        return Outcome("ok", _render(get(row["tool_key"]), row["result"]), row["result"])
    return Outcome(row["status"], f"{row['error_code']}: {row['error_detail']}",
                   code=row["error_code"] or "")


def _render(tool: Tool | None, result: dict[str, Any] | None) -> str:
    text = json.dumps(result, default=str, ensure_ascii=False)
    return privacy.fence(tool.key, text) if tool and tool.untrusted else text


def _bounded(tool: Tool, result: dict[str, Any]) -> dict[str, Any]:
    clean, _ = privacy.redact(json.loads(json.dumps(result, default=str)))
    if len(json.dumps(clean, default=str)) <= tool.max_result_chars:
        return clean
    # Shorten the longest list, and say so: a silently cut result reads like the whole answer.
    while len(json.dumps(clean, default=str)) > tool.max_result_chars:
        lists = [(k, v) for k, v in clean.items() if isinstance(v, list) and len(v) > 1]
        if not lists:
            return {"truncated": True,
                    "text": json.dumps(clean, default=str)[: tool.max_result_chars]}
        key, values = max(lists, key=lambda kv: len(json.dumps(kv[1], default=str)))
        clean[key] = values[: len(values) // 2]
        clean["truncated"] = True
    return clean


def is_tainted(task_id: int) -> bool:
    """May this task's context hold text written by outsiders? Its inputs can come from a ticket or an
    event, and an earlier step or a child passes on what it read, so those count as well."""
    if one("SELECT inputs <> '{}'::jsonb AS given FROM agent_tasks WHERE task_id = %s",
           (task_id,))["given"]:
        return True
    keys = [r["tool_key"] for r in q("""SELECT DISTINCT tool_key FROM agent_tool_calls
              WHERE status = 'ok' AND (task_id = %s
                OR task_id IN (SELECT depends_on_id FROM task_dependencies WHERE task_id = %s)
                OR task_id IN (SELECT task_id FROM agent_tasks WHERE parent_task_id = %s))""",
                                     (task_id, task_id, task_id))]
    return any((t := get(k)) is not None and t.untrusted for k in keys)


def execute(ctx: Context, call_ref: str, tool_key: str, args: Any) -> Outcome:
    row = one("SELECT * FROM agent_tool_calls WHERE run_id = %s AND call_ref = %s",
              (ctx.run["id"], call_ref))
    tool = get(tool_key)
    if row is not None:
        if row["status"] == "awaiting_approval":
            return _after_approval(ctx, row, tool)
        if row["status"] != "started":
            return _stored(row)
        if row["mutates"]:
            # The process died mid-call. Whether the effect happened is not knowable from here.
            _finish(row["id"], "unknown", code="interrupted",
                    detail="The process stopped during this action. Check whether it happened.")
            return _stored(one("SELECT * FROM agent_tool_calls WHERE id = %s", (row["id"],)))
        q("DELETE FROM agent_tool_calls WHERE id = %s", (row["id"],))

    if tool is None:
        return _refuse(ctx, call_ref, tool_key[:80], args, None, "denied", "unknown_tool",
                       "There is no such tool.")
    used = one("SELECT count(*) AS n FROM agent_tool_calls WHERE run_id = %s", (ctx.run["id"],))["n"]
    limit = min(ctx.definition["config"]["limits"]["tool_calls"],
                config.integer("AGENT_MAX_TOOL_CALLS_PER_RUN"))
    # Finishing and asking for help stay possible at the limit, or a run could only crash.
    if used >= limit and tool.key not in ("company.submit_result", "company.request_human"):
        return _refuse(ctx, call_ref, tool.key, args, tool, "denied", "tool_limit",
                       "The tool-call limit for this run is reached. Submit what you have.")
    try:
        schemas.validate(args, tool.args)
    except schemas.SchemaError as exc:
        return _refuse(ctx, call_ref, tool.key, args, tool, "invalid", "invalid_arguments", str(exc))
    if tool.mutates and privacy.holds_secret(args):
        return _refuse(ctx, call_ref, tool.key, args, tool, "invalid", "secret_in_arguments",
                       "The arguments contain something that looks like a credential.")
    decision = policy_engine.decide(ctx.org_id, ctx.definition, ctx.task, tool.key,
                                    tainted=is_tainted(ctx.task["task_id"]))
    if decision.verdict == "deny":
        return _refuse(ctx, call_ref, tool.key, args, tool, "denied", decision.code, decision.reason)
    recent = one("""SELECT count(*) AS n FROM agent_tool_calls WHERE org_id = %s AND tool_key = %s
                    AND created_at > now() - interval '1 hour' AND status <> 'denied'""",
                 (ctx.org_id, tool.key))["n"]
    if recent >= tool.per_hour:
        return _refuse(ctx, call_ref, tool.key, args, tool, "denied", "rate_limited",
                       "This tool's hourly limit is reached.")

    # Scoped to the task, not the run, so a retry cannot repeat an effect a previous attempt had.
    key = (schemas.digest([ctx.task["task_id"], tool.key, tool.version, args])
           if tool.mutates else None)
    if decision.verdict == "approve":
        problem = tool.revalidate(ctx, args) if tool.revalidate else None
        if problem:
            return _refuse(ctx, call_ref, tool.key, args, tool, "error", "precondition", problem)
        approval = approvals.request(ctx, tool, args, idempotency_key=key or "",
                                     why=decision.reason)
        _insert(ctx, call_ref, tool.key, args, tool, "awaiting_approval", approval_id=approval["id"])
        return Outcome("waiting", f"Waiting for a person to decide approval #{approval['id']}.")
    return _run(ctx, call_ref, tool, args, key)


def _after_approval(ctx: Context, row: dict, tool: Tool | None) -> Outcome:
    approval = approvals.current(row["approval_id"])
    if approval["status"] == "pending":
        return Outcome("waiting", f"Waiting for a person to decide approval #{approval['id']}.")
    if approval["status"] != "approved":
        text = {"rejected": "A person rejected this.", "expired": "Nobody decided in time.",
                "executed": "This was already carried out."}.get(approval["status"],
                                                                   "The request was withdrawn.")
        if approval["comment"]:
            text += f" Comment: {approval['comment']}"
        _finish(row["id"], "denied", code=approval["status"], detail=text)
        return _stored(one("SELECT * FROM agent_tool_calls WHERE id = %s", (row["id"],)))
    problem = approvals.recheck(ctx, tool, approval)
    if problem:
        approvals.invalidate(approval["id"], problem)
        _finish(row["id"], "denied", code="invalidated", detail=problem)
        return _stored(one("SELECT * FROM agent_tool_calls WHERE id = %s", (row["id"],)))
    assert tool is not None
    if not approvals.claim(approval["id"]):       # another worker is already executing it
        _finish(row["id"], "unknown", code="claimed", detail="Another worker took this approval.")
        return _stored(one("SELECT * FROM agent_tool_calls WHERE id = %s", (row["id"],)))
    ctx = replace(ctx, approved_by=approval["decided_by"])
    # The approved payload from the approvals table, not whatever the transcript says.
    return _run(ctx, row["call_ref"], tool, approval["args"], approval["idempotency_key"],
                call_id=row["id"])


def _run(ctx: Context, call_ref: str, tool: Tool, args: dict, key: str | None,
         call_id: int | None = None) -> Outcome:
    try:
        if call_id is None:
            call_id = _insert(ctx, call_ref, tool.key, args, tool, "started", idem=key)
        else:
            q("UPDATE agent_tool_calls SET status = 'started', idempotency_key = %s WHERE id = %s",
              (key, call_id))
    except psycopg.errors.UniqueViolation:
        before = one("""SELECT * FROM agent_tool_calls WHERE idempotency_key = %s
                        AND status IN ('started','ok','unknown')""", (key,))
        if before and before["status"] == "ok":
            _insert(ctx, call_ref, tool.key, args, tool, "ok", result=before["result"])
            return _stored(before)
        return _refuse(ctx, call_ref, tool.key, args, tool, "unknown", "already_started",
                       "An earlier attempt started this action and did not finish it.")
    ctx = replace(ctx, idempotency_key=key or "")
    started = time.monotonic()
    for attempt in (1, 2):
        future = _pool.submit(tool.handler, ctx, args)
        try:
            result = future.result(timeout=tool.timeout_seconds)
            break
        except FutureTimeout:
            future.cancel()
            return _fail(call_id, tool, started, ToolFailure(
                "timeout", "The tool did not finish in time.", unknown=tool.mutates))
        except ToolFailure as exc:
            if tool.mutates or not tool.retry or attempt == 2 or exc.code not in (
                    "unreachable", "upstream_error"):
                return _fail(call_id, tool, started, exc)
            time.sleep(0.5)
        except Exception as exc:  # noqa: BLE001 - one tool's defect must not end the run
            log.exception("agent tool %s failed", tool.key)
            return _fail(call_id, tool, started, ToolFailure(
                "internal_error", f"The tool failed ({type(exc).__name__}).",
                # Inside this database a failed statement rolled back; outside, nobody knows.
                unknown=tool.mutates and tool.external))
    problem = _check_result(tool, result)
    if problem:
        return _fail(call_id, tool, started, ToolFailure("bad_result", problem,
                                                         unknown=tool.mutates and tool.external))
    if tool.verify is not None:
        try:
            verified = tool.verify(ctx, args, result)
        except ToolFailure:
            verified = False
        if not verified:
            return _fail(call_id, tool, started, ToolFailure(
                "not_verified", "The action ran but reading it back did not confirm it.",
                unknown=True))
    clean = _bounded(tool, result)
    _finish(call_id, "ok", result=clean, started=started)
    return Outcome("ok", _render(tool, clean), clean)


def _check_result(tool: Tool, result: Any) -> str | None:
    if not isinstance(result, dict):
        return "The tool did not return an object."
    for name, kind in tool.returns.items():
        if name not in result:
            return f"The tool left out {name}."
        value = result[name]
        if value is not None and not schemas.is_type(value, kind):
            return f"The tool returned {name} as the wrong type."
    extra = set(result) - set(tool.returns)
    return f"The tool returned an undeclared field: {sorted(extra)[0]}." if extra else None


def _fail(call_id: int, tool: Tool, started: float, exc: ToolFailure) -> Outcome:
    status = "unknown" if exc.unknown else "error"
    detail = privacy.redact_text(str(exc))[0]
    _finish(call_id, status, code=exc.code, detail=detail, started=started)
    return Outcome(status, f"{exc.code}: {detail}", code=exc.code)


def _refuse(ctx: Context, call_ref: str, key: str, args: Any, tool: Tool | None, status: str,
            code: str, detail: str) -> Outcome:
    _insert(ctx, call_ref, key, args, tool, status, code=code, detail=detail)
    return Outcome(status, f"{code}: {detail}", code=code)


def _insert(ctx: Context, call_ref: str, key: str, args: Any, tool: Tool | None, status: str, *,
            code: str | None = None, detail: str | None = None, approval_id: int | None = None,
            result: dict | None = None, idem: str | None = None) -> int:
    clean = privacy.redact(args if isinstance(args, dict) else {"invalid": str(args)[:500]})[0]
    done = None if status in ("started", "awaiting_approval") else datetime.now(timezone.utc)
    return one("""INSERT INTO agent_tool_calls (org_id, run_id, task_id, agent_key, call_ref, tool_key,
                    tool_version, mutates, args, args_hash, status, error_code, error_detail, result,
                    idempotency_key, approval_id, finished_at)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
               (ctx.org_id, ctx.run["id"], ctx.task["task_id"], ctx.agent_key, call_ref, key,
                tool.version if tool else None, bool(tool and tool.mutates),
                json.dumps(clean, default=str), schemas.digest(args), status, code, detail,
                json.dumps(result, default=str) if result is not None else None,
                idem, approval_id, done))["id"]


def _finish(call_id: int, status: str, *, result: dict | None = None, code: str | None = None,
            detail: str | None = None, started: float | None = None) -> None:
    q("""UPDATE agent_tool_calls SET status = %s, result = %s, error_code = %s, error_detail = %s,
                latency_ms = COALESCE(%s, latency_ms), finished_at = now() WHERE id = %s""",
      (status, json.dumps(result, default=str) if result is not None else None, code, detail,
       int((time.monotonic() - started) * 1000) if started else None, call_id))
