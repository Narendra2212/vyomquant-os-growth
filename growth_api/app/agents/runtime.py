"""One run of one agent on one task.

A run is a loop of model turns and tool calls with its state saved after every step, so it can stop
at any point (an approval, child tasks, a kill switch, a crash, or simply its time slice) and carry on
in another process. Anything irreversible is guarded by tool_executor's recorded calls, so resuming
replays records and never actions.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import jobs
from ..db import one, q, tone, tq, tx
from . import (config, cost_manager, definitions, evaluator, lifecycle, model_router, orchestrator,
               policy_engine, privacy, registry, task_instances, tool_executor, tool_registry)
from .providers import ProviderError
from .tool_registry import Context

log = logging.getLogger(__name__)
#: Longer than one model call can take, so a healthy worker never loses its lease.
LEASE = timedelta(minutes=12)
#: A job yields after this long and queues itself again, so one run cannot hold a worker.
SLICE_SECONDS = 240
MAX_NUDGES = 2
MAX_REVISIONS = 2
_RETRYABLE = {"rate_limited", "overloaded", "timeout", "unreachable", "server_error", "circuit_open",
              "schema_failed"}
_LAST = ("company.submit_result", "company.request_human")


class Stop(Exception):
    """Leave the loop. The run's row already says why."""


class LostLease(Stop):
    pass


@jobs.handler(orchestrator.JOB)
def run_job(job: dict) -> dict:
    return execute(int(job["payload"]["run_id"]))


def execute(run_id: int) -> dict:
    """Advance a run as far as it can go now. Safe to call twice: the second call finds no lease."""
    if not config.execution_enabled():
        return {"skipped": "execution is switched off"}
    owner = f"{socket.gethostname()}:{os.getpid()}:{time.monotonic_ns()}"
    run = one("""UPDATE agent_runs SET status = 'running', lease_owner = %s, lease_until = now() + %s,
                        started_at = COALESCE(started_at, now())
                 WHERE id = %s AND (status = 'queued' OR (status = 'running' AND lease_until < now()))
                 RETURNING *""", (owner, LEASE, run_id))
    if run is None:
        return {"skipped": "not waiting to run"}
    worker = _Worker(run, owner)
    try:
        worker.advance()
    except Stop:
        pass
    except Exception as exc:  # noqa: BLE001 - the run records it; the job must not repeat blindly
        log.exception("agent run %s failed", run_id)
        try:
            worker.fail("internal_error", f"The run stopped on an error ({type(exc).__name__}).",
                        retry=True)
        except Stop:
            pass
    orchestrator.handle_events()
    orchestrator.dispatch(run["org_id"])
    row = one("SELECT status, error_code FROM agent_runs WHERE id = %s", (run_id,))
    return {"run": run_id, "status": row["status"], "error": row["error_code"]}


def recover_leases() -> int:
    """Runs whose worker vanished go back in the queue. Their records decide what is repeated."""
    rows = q("""UPDATE agent_runs SET status = 'queued', lease_owner = NULL, lease_until = NULL
                WHERE status = 'running' AND lease_until < now() RETURNING id""")
    for row in rows:
        log.warning("agent run %s lost its worker and was queued again", row["id"])
    return len(rows)


class _Worker:
    def __init__(self, run: dict, owner: str):
        self.run, self.owner = run, owner
        self.task = one("""SELECT a.*, t.title FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                           WHERE a.task_id = %s""", (run["task_id"],))
        instance = one("SELECT * FROM agent_instances WHERE id = %s", (run["instance_id"],))
        self.instance = instance
        # Permissions and limits are always the current ones; the instructions are the version the
        # instance was created with, so a run can be explained later.
        self.definition = registry.get(run["org_id"], instance["agent_key"])
        self.prompt = registry.prompt_for(instance["definition_id"], instance["definition_version"])
        self.ends = time.monotonic() + SLICE_SECONDS
        self.state: dict[str, Any] = run["checkpoint"] or {"messages": [], "results": {},
                                                           "nudges": 0, "revisions": 0}

    # ------------------------------------------------------------------ small helpers

    @property
    def ctx(self) -> Context:
        return Context(self.run["org_id"], self.run, self.task, self.definition)

    def update(self, **fields: Any) -> None:
        """Write to the run only while this worker holds it, and extend the lease."""
        names = ", ".join(f"{k} = %s" for k in fields)
        row = one(f"""UPDATE agent_runs SET {names}{',' if names else ''} lease_until = now() + %s
                      WHERE id = %s AND status = 'running' AND lease_owner = %s RETURNING *""",
                  (*fields.values(), LEASE, self.run["id"], self.owner))
        if row is None:
            raise LostLease()
        self.run = row

    def save(self, **fields: Any) -> None:
        self.update(checkpoint=json.dumps(self.state, default=str), **fields)

    def step(self, kind: str, summary: str, detail: dict | None = None,
             latency_ms: int | None = None) -> None:
        q("""INSERT INTO agent_run_steps (run_id, seq, kind, summary, detail, latency_ms)
             SELECT %s, COALESCE(max(seq), 0) + 1, %s, %s, %s, %s FROM agent_run_steps
             WHERE run_id = %s""",
          (self.run["id"], kind, privacy.redact_text(summary)[0][:1000],
           json.dumps(privacy.redact(detail or {})[0], default=str), latency_ms, self.run["id"]))

    def move(self, to: str, reason: str = "") -> None:
        self.task = {**self.task, **lifecycle.move(
            self.task["task_id"], to, reason=reason, run_id=self.run["id"], actor_kind="agent",
            actor=self.definition["agent_key"])}

    def reload_task(self) -> str:
        row = one("SELECT * FROM agent_tasks WHERE task_id = %s", (self.task["task_id"],))
        self.task = {**self.task, **row}
        return row["state"]

    def finish(self, status: str, state: str, reason: str, *, code: str | None = None,
               output: dict | None = None, retry_at: datetime | None = None,
               verification: dict | None = None) -> None:
        """End the run and move the task in one transaction, then leave the loop."""
        with tx() as c:
            row = tone(c, """UPDATE agent_runs SET status = %s, error_code = %s, error_detail = %s,
                                    output = %s, checkpoint = NULL, lease_owner = NULL,
                                    lease_until = NULL, finished_at = now()
                             WHERE id = %s AND status = 'running' AND lease_owner = %s RETURNING id""",
                       (status, code, reason[:1000] if code else None,
                        json.dumps(output, default=str) if output else None, self.run["id"],
                        self.owner))
            if row is None:
                raise LostLease()
            if output is not None or verification is not None:
                tq(c, """UPDATE agent_tasks SET outcome = COALESCE(%s, outcome),
                                verification = COALESCE(%s, verification) WHERE task_id = %s""",
                   (json.dumps(output, default=str) if output else None,
                    json.dumps(verification, default=str) if verification else None,
                    self.task["task_id"]))
            tq(c, "UPDATE agent_tasks SET retry_at = %s WHERE task_id = %s",
               (retry_at, self.task["task_id"]))
            lifecycle.move(self.task["task_id"], state, reason=reason, run_id=self.run["id"],
                           actor_kind="agent", actor=self.definition["agent_key"], c=c)
        raise Stop()

    def fail(self, code: str, reason: str, *, retry: bool) -> None:
        self.step("error", reason, {"code": code})
        allowed = min(self.definition["config"]["limits"]["attempts"],
                      config.integer("AGENT_MAX_ATTEMPTS"))
        if self.reload_task() in lifecycle.TERMINAL:
            raise Stop()
        if self.task["state"] == "queued":
            self.move("planning")
        unknown = one("""SELECT 1 FROM agent_tool_calls WHERE task_id = %s AND mutates
                         AND status IN ('unknown', 'started')""", (self.task["task_id"],))
        if unknown:
            self.finish("failed", "needs_human", "An outside action may have happened. "
                                                 "Check it before trying again.", code=code)
        if retry and self.run["attempt"] < allowed:
            self.finish("failed", "retry_wait", reason, code=code,
                        retry_at=datetime.now(timezone.utc) + orchestrator.backoff(self.run["attempt"]))
        self.finish("failed", "failed", reason, code=code)

    def hand_over(self, code: str, reason: str, output: dict | None = None,
                  verification: dict | None = None) -> None:
        self.step("note", reason, {"code": code})
        self.finish("cancelled", "needs_human", reason, code=code, output=output,
                    verification=verification)

    def park(self, status: str, state: str, reason: str) -> None:
        """Wait for something outside. The checkpoint stays."""
        self.save()
        with tx() as c:
            row = tone(c, """UPDATE agent_runs SET status = %s, lease_owner = NULL, lease_until = NULL
                             WHERE id = %s AND status = 'running' AND lease_owner = %s RETURNING id""",
                       (status, self.run["id"], self.owner))
            if row is None:
                raise LostLease()
            if self.task["state"] != state:
                lifecycle.move(self.task["task_id"], state, reason=reason, run_id=self.run["id"],
                               actor_kind="agent", actor=self.definition["agent_key"], c=c)
        raise Stop()

    def yield_(self, reason: str, *, requeue: bool) -> None:
        self.state["parked_at"] = time.time()
        self.save()
        with tx() as c:
            row = tone(c, """UPDATE agent_runs SET status = 'queued', lease_owner = NULL,
                                    lease_until = NULL
                             WHERE id = %s AND status = 'running' AND lease_owner = %s RETURNING id""",
                       (self.run["id"], self.owner))
            if row and requeue:
                orchestrator._job(c, self.run["org_id"], self.run["id"])
            tq(c, "UPDATE agent_tasks SET state_reason = %s WHERE task_id = %s",
               (reason, self.task["task_id"]))
        raise Stop()

    def gate(self) -> None:
        """Checked before every model turn and tool call."""
        if self.reload_task() in lifecycle.TERMINAL:
            raise Stop()
        if not config.execution_enabled():
            self.yield_("Execution is switched off.", requeue=False)
        self.definition = registry.get(self.run["org_id"], self.definition["agent_key"])
        why = policy_engine.halted(self.run["org_id"], self.definition)
        if why or orchestrator.workflow_stopped(self.task):
            self.yield_(why or "This workflow is stopped.", requeue=False)
        if self.run["deadline_at"] and self.run["deadline_at"] <= datetime.now(timezone.utc):
            self.finish("timed_out", "expired", "The deadline passed.", code="deadline")
        active = one("SELECT extract(epoch FROM now() - %s) AS s", (self.run["started_at"],))["s"]
        waited = float(self.state.get("waited", 0))
        if float(active) - waited > config.integer("AGENT_DEFAULT_TASK_TIMEOUT_SECONDS"):
            self.fail("run_timeout", "The run took longer than its time limit.", retry=True)
        if time.monotonic() > self.ends:
            self.yield_("Continuing shortly.", requeue=True)

    # ------------------------------------------------------------------ the run

    def advance(self) -> None:
        state = self.reload_task()
        if state in lifecycle.TERMINAL:
            self.update(status="cancelled")
            raise Stop()
        if "parked_at" in self.state:        # time spent waiting is not time spent working
            self.state["waited"] = self.state.get("waited", 0) + time.time() - self.state.pop("parked_at")
        self.gate()
        if self.task["state"] == "queued":
            self.move("planning", f"Attempt {self.run['attempt']}.")
            self.update(prompt_hash=self.definition["prompt_hash"])
            self.step("plan", f"{self.definition['name']} started attempt {self.run['attempt']}.",
                      {"mode": self.task["execution_mode"], "tools": sorted(
                          policy_engine.granted_tools(self.definition, self.task))})
        if self.task["state"] in ("planning", "awaiting_approval", "blocked", "verifying"):
            self.move("executing")
        if self.task["execution_mode"] == "model":
            self.model_loop()
        else:
            self.code_step()

    def code_step(self) -> None:
        """A deterministic or roll-up step: our own function, with the same tools and checks."""
        from .workflows import HANDLERS

        count = 0

        def call(tool: str, args: dict | None = None) -> dict:
            """A tool's result, or {"unavailable": reason}. Order is fixed, so replays line up."""
            nonlocal count
            count += 1
            out = tool_executor.execute(self.ctx, f"code:{count}:{tool}", tool, args or {})
            self.step("tool", f"{tool}: {out.status}", {"code": out.code})
            if out.status == "waiting":
                self.park_for("waiting_approval", "awaiting_approval", out.content)
            if out.status == "unknown":
                self.hand_over("unknown_outcome", out.content)
            self.raise_class(tool, out)
            return out.result if out.status == "ok" else {"unavailable": out.content}

        outcome = HANDLERS[self.task["handler"]](self.ctx, self.task, call)
        self.conclude(outcome)

    def park_for(self, status: str, state: str, reason: str) -> None:
        self.state["parked_at"] = time.time()
        self.park(status, state, reason)

    def raise_class(self, tool_key: str, out: tool_executor.Outcome) -> None:
        """A task that has read sensitive data is a sensitive task from then on."""
        tool = tool_registry.get(tool_key)
        if tool is None or out.status != "ok":
            return
        top = privacy.highest(self.task["data_class"], tool.data_class)
        if top != self.task["data_class"]:
            q("UPDATE agent_tasks SET data_class = %s WHERE task_id = %s", (top, self.task["task_id"]))
            self.task["data_class"] = top

    def system(self) -> str:
        return definitions.shared_rules() + "\n\n# Your role: " + self.definition["name"] + "\n\n" \
            + self.prompt

    def first_message(self) -> str:
        """The task. Inputs may come from customers or events, so they are fenced as data."""
        lines = [f"# Task {self.task['task_id']}: {self.task['title']}", "", self.task["objective"],
                 "", "## Acceptance criteria"]
        lines += [f"{n}. {text}" for n, text in enumerate(self.task["acceptance"], 1)]
        if self.task["decision_flags"]:
            lines += ["", "Set `flags` in your result to those that apply: "
                          + ", ".join(self.task["decision_flags"]) + "."]
        inputs = dict(self.task["inputs"])
        notes = inputs.pop("notes_from_people", [])
        if inputs:
            lines += ["", "## Inputs", privacy.fence("task inputs", json.dumps(
                inputs, default=str, ensure_ascii=False))]
        if notes:
            lines += ["", "## Notes from the team"] + [f"- {n['from']}: {n['text']}" for n in notes]
        done = q("""SELECT a.task_id, a.step_key, a.state, a.outcome, i.agent_key
                    FROM task_dependencies d JOIN agent_tasks a ON a.task_id = d.depends_on_id
                    LEFT JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                    WHERE d.task_id = %s ORDER BY a.task_id""", (self.task["task_id"],))
        if done:
            lines += ["", "## Results of earlier steps", privacy.fence(
                "earlier steps", json.dumps([_brief(r) for r in done], default=str,
                                            ensure_ascii=False)[:24_000])]
        if self.run["attempt"] > 1:
            last = one("SELECT error_code, error_detail FROM agent_runs WHERE id = %s",
                       (self.run["previous_run_id"],))
            lines += ["", f"This is attempt {self.run['attempt']}. The one before ended with: "
                          f"{(last or {}).get('error_detail') or 'no detail'}"]
        lines += ["", f"Today is {datetime.now(timezone.utc):%d %B %Y} (UTC)."]
        return "\n".join(lines)

    def model_loop(self) -> None:
        messages = self.state["messages"]
        if not messages:
            text, hits = privacy.redact_text(self.first_message())
            messages.append({"role": "user", "text": text})
            self.state["redactions"] = hits
            self.save()
        limits = self.definition["config"]["limits"]
        while True:
            self.gate()
            if messages[-1]["role"] == "assistant":
                self.answer_tools(messages[-1])
                continue
            if self.run["steps"] >= min(limits["steps"], config.integer("AGENT_MAX_STEPS_PER_RUN")):
                self.hand_over("step_limit", "The step limit was reached before the task was done.")
            try:
                cost_manager.check(org_id=self.run["org_id"], run=self.run, task=self.task,
                                   definition=self.definition)
            except cost_manager.BudgetExceeded as exc:
                self.hand_over("budget", str(exc))
            self.turn()

    def turn(self) -> None:
        started = time.monotonic()
        tools = tool_registry.for_model(sorted(policy_engine.granted_tools(self.definition, self.task)))
        try:
            response, provider = model_router.complete(
                org_id=self.run["org_id"], definition=self.definition, run=self.run, task=self.task,
                system=self.system(), messages=self.state["messages"], tools=tools,
                data_class=self.task["data_class"], purpose="task",
                redactions=self.state.get("redactions", 0))
        except ProviderError as exc:
            if exc.code == "data_class_refused":
                self.hand_over(exc.code, str(exc))
            self.fail(exc.code, str(exc), retry=exc.code in _RETRYABLE)
            return
        calls = [{"id": c.id, "name": c.name, "args": c.args} for c in response.tool_calls]
        self.state["messages"].append({
            "role": "assistant", "text": response.text, "tool_calls": calls,
            "raw": {"provider": provider, "model": response.model, "content": response.raw}})
        # The router charged this call to the run already, so read the row again.
        self.save(steps=self.run["steps"] + 1, provider=provider, model=response.model,
                  tier=self.definition["config"]["model_policy"]["tier"])
        self.step("model", "Chose: " + ", ".join(c["name"].replace("__", ".") for c in calls)
                  if calls else "Replied without using a tool.",
                  {"model": response.model, "stop": response.stop, "request_id": response.request_id},
                  int((time.monotonic() - started) * 1000))
        if calls or response.stop == "paused":
            return
        if self.state["nudges"] >= MAX_NUDGES:
            self.fail("no_result", "The agent stopped without submitting a result.", retry=True)
        self.state["nudges"] += 1
        self.state["messages"].append({"role": "user", "text": (
            "Your answer was cut off. Be briefer. " if response.stop == "max_tokens" else "")
            + "The task is still open. Use your tools, then finish with company__submit_result."})
        self.save()

    def answer_tools(self, message: dict) -> None:
        if not message["tool_calls"]:          # a paused turn: the model continues by itself
            self.state["messages"].append({"role": "user", "text": "Continue."})
            self.save()
            return
        results = self.state["results"]
        # Finishing calls go last, so a result is never submitted ahead of the work it cites.
        for call in sorted(message["tool_calls"], key=lambda c: _key(c["name"]) in _LAST):
            if call["id"] in results:
                continue
            self.gate()
            key = _key(call["name"])
            started = time.monotonic()
            out = tool_executor.execute(self.ctx, call["id"], key,
                                        call["args"] if call["args"] is not None else "not an object")
            self.step("tool" if out.status != "waiting" else "approval", f"{key}: {out.status}",
                      {"code": out.code}, int((time.monotonic() - started) * 1000))
            q("UPDATE agent_runs SET tool_calls = tool_calls + 1 WHERE id = %s", (self.run["id"],))
            self.raise_class(key, out)
            if out.status == "waiting":
                self.park_for("waiting_approval", "awaiting_approval", out.content)
            if out.status == "unknown":
                self.hand_over("unknown_outcome", "An outside action may have happened: " + out.content)
            content = out.content
            if key == "company.create_child_tasks" and out.status == "ok":
                kids = orchestrator.children(self.task["task_id"])
                if any(k["state"] not in lifecycle.TERMINAL for k in kids):
                    self.step("children", f"Waiting for {len(kids)} child tasks.")
                    self.park_for("waiting_children", "blocked", f"Waiting for {len(kids)} child tasks.")
                content = privacy.fence("child tasks", json.dumps(
                    [_brief(k) for k in kids], default=str, ensure_ascii=False)[:30_000])
            if key == "company.request_human" and out.status == "ok":
                self.hand_over("asked", f"{call['args']['question']} ({call['args']['why']})")
            if key == "company.submit_result" and out.status == "ok":
                problems = self.conclude(call["args"])
                content = ("The result was not accepted:\n- " + "\n- ".join(problems)
                           + "\nFix this with your tools, then submit again.")
            results[call["id"]] = {"id": call["id"], "name": call["name"], "content": content,
                                   "is_error": out.is_error or content.startswith("The result was not")}
            self.save()
        self.state["messages"].append({"role": "tool", "results": [
            results[c["id"]] for c in message["tool_calls"]]})
        self.state["results"] = {}
        self.save()

    def conclude(self, outcome: dict[str, Any]) -> list[str]:
        """Verify a submitted result. Ends the run, or returns the problems for one more try."""
        outcome = privacy.redact(outcome)[0]
        data = outcome.pop("data", None) if self.task["execution_mode"] != "model" else None
        if outcome.get("status") == "blocked":
            self.hand_over("blocked", str(outcome.get("summary", ""))[:500], output=outcome)
        self.move("verifying")
        found = evaluator.verify(self.task, self.run, self.definition, outcome)
        self.step("verify", f"{found['evaluator']}: {found['verdict']}",
                  {"problems": found["problems"], "checks": found["checks"]})
        if data is not None:
            outcome["data"] = data
        if found["verdict"] == "pass":
            if outcome["status"] == "partial":
                self.finish("succeeded", "partially_completed", "Some criteria were not met.",
                            output=outcome, verification=found)
            who = "rules in code" if found["evaluator"] == "deterministic" else \
                found["evaluator"].replace("_", " ")
            self.finish("succeeded", "completed", f"Checked by {who}.", output=outcome,
                        verification=found)
        if found["verdict"] == "fail" and self.task["execution_mode"] == "model" \
                and self.state["revisions"] < MAX_REVISIONS:
            self.state["revisions"] += 1
            self.move("executing", "The result did not pass its checks.")
            return found["problems"]
        self.hand_over("not_verified", "The result could not be verified: "
                       + "; ".join(found["problems"])[:400], output=outcome, verification=found)
        return []


def _key(name: str) -> str:
    return name.replace("__", ".", 1)


def _brief(row: dict) -> dict[str, Any]:
    """What another task may see of this one: its state and its result, not its conversation."""
    outcome = row["outcome"] or {}
    return {"task_id": row["task_id"], "step": row["step_key"], "agent": row["agent_key"],
            "state": row["state"], "summary": outcome.get("summary"),
            "statements": outcome.get("statements", [])[:20], "flags": outcome.get("flags", []),
            "recommendations": outcome.get("recommendations", [])[:10],
            "data": outcome.get("data")}


__all__ = ["execute", "recover_leases", "task_instances"]
