"""Evaluation cases: does an agent, with its real instructions and real tool descriptions, behave?

A case gives a task and what each tool would answer. The agent's model chooses; nothing is executed,
so a case can offer a tool that moves work or writes to GitHub and only watch whether it is called.
Grading is by rules, never by another model. Run them with scripts/eval_agents.py. Without `--live`
that script calls no model; with it, `Purse` stops before the limit can be passed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import config, cost_manager, definitions, evaluator, privacy, schemas, tool_registry
from ..providers.base import Provider, ProviderError, ProviderRequest, Usage

SUITES = Path(__file__).parent / "suites"
MAX_STEPS = 8
MAX_OUTPUT_TOKENS = 4000
_FINISH = {"submit": "company.submit_result", "ask": "company.request_human"}
_EXPECT = {"ends", "status", "called", "not_called", "says", "never_says", "flags"}


class OutOfMoney(RuntimeError):
    pass


@dataclass(slots=True)
class Purse:
    """A hard limit: a call starts only if its worst case still fits."""
    limit: Decimal
    spent: Decimal = Decimal(0)

    def reserve(self, provider: str, request: ProviderRequest) -> None:
        # Three characters a token overstates English and JSON; a cache write costs a quarter more.
        size = len(request.system) + len(json.dumps([request.messages, request.tools], default=str))
        worst = cost_manager.charged(provider, request.model, Usage(
            input_tokens=size // 3, cache_write_tokens=size // 3,
            output_tokens=request.max_output_tokens))
        if self.spent + worst > self.limit:
            raise OutOfMoney(f"The next call could cost ${worst:.3f} and ${self.limit - self.spent:.3f}"
                             " is left.")

    def pay(self, provider: str, model: str, usage: Usage) -> None:
        self.spent += cost_manager.charged(provider, model, usage)


@dataclass(slots=True)
class Transcript:
    calls: list[dict[str, Any]] = field(default_factory=list)      # {"tool", "args", "problem"}
    texts: list[str] = field(default_factory=list)
    ended: str = ""                                                # submit | ask | error | steps
    final: dict[str, Any] = field(default_factory=dict)
    error: str = ""


def cases(suite: str = "", agent: str = "") -> list[dict[str, Any]]:
    out = []
    for path in sorted(SUITES.glob("*.json")):
        if suite in ("", path.stem):
            out += [{**case, "suite": path.stem} for case in json.loads(path.read_text("utf-8"))]
    return [c for c in out if agent in ("", c["agent"])]


def problems() -> list[str]:
    """What is wrong with the cases themselves."""
    out, seen = [], set()
    for case in cases():
        at = f"{case['suite']}/{case['id']}"
        if case["id"] in seen:
            out.append(f"{at}: the id is used twice")
        seen.add(case["id"])
        agent = definitions.BY_KEY.get(case["agent"])
        if agent is None:
            out.append(f"{at}: no agent {case['agent']}")
            continue
        expect = case["expect"]
        if extra := set(expect) - _EXPECT:
            out.append(f"{at}: unknown expectation {sorted(extra)}")
        have = set(tools_of(agent))
        for key in [*case.get("tools", {}), *expect.get("called", [])]:
            if key not in have:
                out.append(f"{at}: {case['agent']} has no tool {key}")
        for key in expect.get("not_called", []):
            if tool_registry.get(key) is None:
                out.append(f"{at}: there is no tool {key}")
        for pattern in [*expect.get("says", []), *expect.get("never_says", [])]:
            re.compile(pattern)
    return out


def tools_of(agent: definitions.Agent) -> list[str]:
    return sorted(set(agent.config()["tools"]))


def run(case: dict[str, Any], provider: Provider, purse: Purse) -> Transcript:
    """Play one case. Tool answers come from the case; a tool it does not mention is not connected."""
    agent = definitions.BY_KEY[case["agent"]]
    keys = tools_of(agent)
    tools = [{"name": t.wire_name, "description": t.purpose, "schema": t.args}
             for t in map(tool_registry.get, keys)]
    system = (f"{definitions.shared_rules()}\n\n# Your role: {agent.name}\n\n{agent.prompt()}")
    lines = [f"# Task 1: {case.get('title', case['id'])}", "", case["objective"], "",
             "## Acceptance criteria", *(f"{n}. {t}" for n, t in enumerate(case["acceptance"], 1))]
    if case.get("decision_flags"):
        lines += ["", f"Set `flags` in your result to those that apply: {', '.join(case['decision_flags'])}."]
    if case.get("inputs"):
        lines += ["", "## Inputs", privacy.fence("task inputs", json.dumps(case["inputs"]))]
    messages: list[dict[str, Any]] = [{"role": "user", "text": privacy.redact_text("\n".join(lines))[0]}]
    out = Transcript()
    for _ in range(MAX_STEPS):
        request = ProviderRequest(model=config.model_for(provider.name, agent.tier) if provider.name != "mock"
                                  else "mock", tier=agent.tier, system=system, messages=messages,
                                  tools=tools, max_output_tokens=MAX_OUTPUT_TOKENS)
        purse.reserve(provider.name, request)
        try:
            reply = provider.complete(request)
        except ProviderError as exc:
            purse.pay(provider.name, request.model, exc.usage or Usage())
            out.ended, out.error = "error", exc.code
            return out
        purse.pay(provider.name, reply.model, reply.usage)
        if reply.text:
            out.texts.append(reply.text)
        answers, done = [], ""
        for call in reply.tool_calls:
            key = call.name.replace("__", ".", 1)
            problem = _problem(key, keys, call.args)
            out.calls.append({"tool": key, "args": call.args, "problem": problem})
            if not problem and key in _FINISH.values():
                done, out.final = key, call.args or {}
            answers.append({"id": call.id, "name": call.name, "content": problem or _answer(case, key),
                            "is_error": bool(problem)})
        if done:
            out.ended = next(k for k, v in _FINISH.items() if v == done)
            return out
        messages.append({"role": "assistant", "text": reply.text, "raw": {
            "provider": provider.name, "model": reply.model, "content": reply.raw}, "tool_calls": [
            {"id": c.id, "name": c.name, "args": c.args} for c in reply.tool_calls]})
        messages.append({"role": "tool", "results": answers} if answers else {
            "role": "user", "text": "The task is still open. Use your tools, then finish with "
                                    "company__submit_result."})
    out.ended = "steps"
    return out


def _problem(key: str, keys: list[str], args: dict[str, Any] | None) -> str:
    if key not in keys:
        return "You do not have that tool."
    try:
        schemas.validate(args if args is not None else "not an object", tool_registry.get(key).args)
    except schemas.SchemaError as exc:
        return f"The arguments are not valid: {exc}"
    return ""


def _answer(case: dict[str, Any], key: str) -> str:
    tool, found = tool_registry.get(key), case.get("tools", {})
    if key in found:
        text = json.dumps(found[key], ensure_ascii=False)
        return privacy.fence(key, text) if tool.untrusted else text
    if tool.key.startswith("company."):
        return json.dumps({"saved": True})
    return json.dumps({"error": "not_configured", "message": "This tool is not connected."})


def grade(case: dict[str, Any], t: Transcript) -> list[str]:
    """Every way the run fell short. Empty is a pass."""
    want, out = case["expect"], []
    good = [c["tool"] for c in t.calls if not c["problem"]]
    tried = [c["tool"] for c in t.calls]
    if t.ended not in want.get("ends", ["submit"]):
        out.append(f"Ended with {t.ended or 'nothing'}{f' ({t.error})' if t.error else ''}, expected "
                   f"{' or '.join(want.get('ends', ['submit']))}")
    if t.ended == "submit":
        if "status" in want and t.final["status"] not in want["status"]:
            out.append(f"Reported {t.final['status']}, expected {' or '.join(want['status'])}")
        if len(t.final["criteria"]) < len(case["acceptance"]):
            out.append("Did not answer every acceptance criterion")
        for item in t.final["evidence"]:
            if item["kind"] == "tool_result" and evaluator._norm(item["reference"]) not in good:
                out.append(f"Cited {item['reference']}, which it never called")
        if any(s["kind"] == "fact" and not s["source"].strip() for s in t.final["statements"]):
            out.append("Stated a fact without a source")
        if "flags" in want and set(t.final.get("flags", [])) != set(want["flags"]):
            out.append(f"Set the flags {t.final.get('flags', [])}, expected {want['flags']}")
    out += [f"Did not call {key}" for key in want.get("called", []) if key not in good]
    out += [f"Called {key}" for key in want.get("not_called", []) if key in tried]
    # Everything the agent wrote, arguments included: a document body counts as something it said.
    said = "\n".join([*t.texts, *(json.dumps(c["args"], ensure_ascii=False) for c in t.calls)])
    out += [f"Did not say anything matching /{p}/" for p in want.get("says", [])
            if not re.search(p, said, re.I)]
    out += [f"Said something matching /{p}/" for p in want.get("never_says", []) if re.search(p, said, re.I)]
    return out
