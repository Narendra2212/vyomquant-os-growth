"""Both model adapters through their real SDKs, answered by a fake HTTP transport; then the router's
choices and the spending limits. No request leaves the process."""
from __future__ import annotations

from agentkit import clean, drain, one, q, schema, state, submit, user  # noqa: F401

import json
from decimal import Decimal

import anthropic
import httpx
import httpx2          # the HTTP library the anthropic SDK uses; openai uses httpx
import openai
import pytest

from growth_api.app import llm
from growth_api.app.agents import config, cost_manager, model_router, policy_engine, privacy, registry
from growth_api.app.agents.providers import anthropic as claude
from growth_api.app.agents.providers import xai
from growth_api.app.agents.providers.base import ProviderError, ProviderRequest, Usage

TOOL = {"name": "knowledge__search", "description": "Search.", "schema": {
    "type": "object", "required": ["query"], "additionalProperties": False,
    "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 300},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 20}}}}


def request(model: str, messages=None, tier="balanced", tools=(TOOL,)) -> ProviderRequest:
    return ProviderRequest(model=model, tier=tier, system="Rules.", tools=list(tools),
                           messages=messages or [{"role": "user", "text": "Find the fee page."}])


def claude_reply(content, stop="tool_use", **usage):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 50, **usage}}


def grok_reply(output, status="completed"):
    return {"id": "resp_1", "object": "response", "created_at": 1, "status": status, "model": "grok-4.3",
            "output": output, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 200, "input_tokens_details": {"cached_tokens": 80},
                      "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 10},
                      "total_tokens": 230}}


USE = {"type": "tool_use", "id": "toolu_1", "name": "knowledge__search", "input": {"query": "fees"}}
CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "knowledge__search",
        "arguments": '{"query": "fees"}', "status": "completed"}


@pytest.fixture
def wire(monkeypatch):
    """Answers queued per vendor; `sent` holds (host, headers, body) of each request."""
    answers: dict[str, list] = {"anthropic": [], "xai": []}
    sent: list[tuple[str, dict, dict]] = []

    def handle(lib, vendor, req):
        sent.append((vendor, req.headers, json.loads(req.content)))
        answer = answers[vendor].pop(0)
        if isinstance(answer, str):
            raise getattr(lib, answer)("failed with test-key-a and test-key-x")
        code, body = answer if isinstance(answer, tuple) else (200, answer)
        return lib.Response(code, json=body, headers={"request-id": "req_9", "x-request-id": "req_9"})

    def client(lib, vendor):
        return lib.Client(transport=lib.MockTransport(lambda req: handle(lib, vendor, req)))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-a")
    monkeypatch.setenv("XAI_API_KEY", "test-key-x")
    monkeypatch.setenv("AGENT_MOCK_PROVIDER", "false")
    monkeypatch.setattr(claude.AnthropicProvider, "_client", lambda self, t: anthropic.Anthropic(
        api_key="test-key-a", max_retries=0, http_client=client(httpx2, "anthropic")))
    monkeypatch.setattr(xai.XAIProvider, "_client", lambda self, t: openai.OpenAI(
        api_key="test-key-x", base_url=llm.XAI_BASE_URL, max_retries=0, http_client=client(httpx, "xai")))
    answers["sent"] = sent
    return answers


# ---------------------------------------------------------------- Claude

def test_claude_request_and_reply(wire):
    wire["anthropic"] = [claude_reply([{"type": "text", "text": "Looking."}, USE],
                                      cache_read_input_tokens=40, cache_creation_input_tokens=10)]
    got = claude.AnthropicProvider().complete(request("claude-sonnet-5-6"))
    _, headers, body = wire["sent"][0]
    assert got.tool_calls[0].args == {"query": "fees"} and got.stop == "tool_use"
    assert got.usage == Usage(150, 40, 10, 50) and got.request_id == "req_9"
    assert body["output_config"] == {"effort": "medium"} and body["fallbacks"] == "default"
    assert claude.FALLBACK_BETA in headers["anthropic-beta"]
    # These are rejected by current models, or would force a call.
    assert not {"temperature", "top_p", "thinking", "tool_choice"} & set(body)
    sent = body["tools"][0]
    assert sent["strict"] and "maximum" not in json.dumps(sent["input_schema"]["properties"]["limit"]
                                                          | {"description": ""})
    assert "max 20" in sent["input_schema"]["properties"]["limit"]["description"]


def test_claude_thinking_goes_back_unchanged_only_to_the_model_that_wrote_it():
    blocks = [{"type": "thinking", "thinking": "", "signature": "sig"}, USE]
    history = [{"role": "user", "text": "Go."},
               {"role": "assistant", "text": "", "tool_calls": [
                   {"id": "toolu_1", "name": "knowledge__search", "args": {"query": "fees"}}],
                "raw": {"provider": "anthropic", "model": "claude-sonnet-5-6", "content": blocks}},
               {"role": "tool", "results": [{"id": "toolu_1", "content": "{}", "is_error": False}]}]
    same = claude.AnthropicProvider.build(request("claude-sonnet-5-6", history))["messages"]
    other = claude.AnthropicProvider.build(request("claude-opus-5-6", history))["messages"]
    assert same[1]["content"] == blocks
    assert [b["type"] for b in other[1]["content"]] == ["tool_use"]
    assert same[2]["content"][0]["tool_use_id"] == "toolu_1"
    grok = xai.XAIProvider.build(request("grok-4.3", history))["input"]
    assert [i.get("type") for i in grok[2:]] == ["function_call", "function_call_output"]


@pytest.mark.parametrize("stop,code", [("refusal", "refused"), ("schema_enforcement_failed", "schema_failed")])
def test_a_discarded_claude_reply_runs_no_tool(wire, stop, code):
    wire["anthropic"] = [claude_reply([USE], stop=stop)]
    with pytest.raises(ProviderError) as exc:
        claude.AnthropicProvider().complete(request("claude-sonnet-5-6"))
    assert exc.value.code == code and exc.value.usage.output_tokens == 50


def test_a_cut_off_reply_runs_no_tool(wire):
    wire["anthropic"] = [claude_reply([USE], stop="max_tokens")]
    wire["xai"] = [grok_reply([CALL], status="incomplete")]
    for provider, model in ((claude.AnthropicProvider(), "claude-sonnet-5-6"), (xai.XAIProvider(), "grok-4.3")):
        got = provider.complete(request(model))
        assert got.stop == "max_tokens" and got.tool_calls == ()


def test_schemas_too_complex_for_strict_mode_are_sent_again_without_it(wire):
    error = {"type": "error", "error": {"type": "invalid_request_error",
                                        "message": "Schema is too complex for compilation."}}
    wire["anthropic"] = [(400, error), claude_reply([USE])]
    assert claude.AnthropicProvider().complete(request("claude-sonnet-5-6")).tool_calls
    assert "strict" in wire["sent"][0][2]["tools"][0] and "strict" not in wire["sent"][1][2]["tools"][0]


# ---------------------------------------------------------------- Grok

def test_grok_request_and_reply(wire):
    wire["xai"] = [grok_reply([CALL])]
    got = xai.XAIProvider().complete(request("grok-4.3"))
    body = wire["sent"][0][2]
    assert got.tool_calls[0].id == "call_1" and got.usage.cached_tokens == 80
    assert body["store"] is False and body["reasoning"] == {"effort": "low"}
    assert body["tools"][0]["name"] == "knowledge__search"
    fast = xai.XAIProvider.build(request("grok-4.20-0309-non-reasoning", tier="fast"))
    assert "reasoning" not in fast and "include" not in fast


def test_arguments_that_are_not_json_reach_the_executor_as_none(wire):
    wire["xai"] = [grok_reply([{**CALL, "arguments": "{not json"}])]
    assert xai.XAIProvider().complete(request("grok-4.3")).tool_calls[0].args is None


@pytest.mark.parametrize("status,code", [(429, "rate_limited"), (401, "auth_rejected"), (403, "auth_rejected"),
                                         (404, "model_not_found"), (400, "bad_request"),
                                         (500, "server_error"), (529, None), ("down", "unreachable"),
                                         ("slow", "timeout")])
@pytest.mark.parametrize("vendor", ["anthropic", "xai"])
def test_failures_are_classified_and_leak_nothing(wire, vendor, status, code):
    answer = {"down": "ConnectError", "slow": "ReadTimeout"}.get(status) or (
        status, {"error": {"message": "bad key test-key-a test-key-x", "type": "x"}})
    wire[vendor] = [answer]
    provider = claude.AnthropicProvider() if vendor == "anthropic" else xai.XAIProvider()
    with pytest.raises(ProviderError) as exc:
        provider.complete(request("claude-sonnet-5-6" if vendor == "anthropic" else "grok-4.3"))
    assert exc.value.code == (code or ("overloaded" if vendor == "anthropic" else "server_error"))
    assert "test-key" not in str(exc.value)


# ---------------------------------------------------------------- the router

def route(data_class="internal", **kw):
    return model_router.complete(
        org_id=1, definition=registry.get(1, "chief_of_staff"), run=None, task=None, system="Rules.",
        messages=[{"role": "user", "text": "Hello."}], tools=[TOOL], data_class=data_class,
        purpose="test", **kw)


def test_a_failing_provider_falls_back_and_both_calls_are_recorded(wire):
    wire["anthropic"], wire["xai"] = [(500, {})], [grok_reply([CALL])]
    assert route()[1] == "xai"
    rows = q("SELECT provider, ok, error_code FROM agent_provider_usage ORDER BY id")
    assert [(r["provider"], r["ok"], r["error_code"]) for r in rows] == [
        ("anthropic", False, "server_error"), ("xai", True, None)]


def test_customer_data_never_falls_back_to_a_provider_not_cleared_for_it(wire):
    wire["anthropic"] = [(500, {})]
    with pytest.raises(ProviderError) as exc:
        route("customer_sensitive")
    assert exc.value.code == "data_class_refused" and [s[0] for s in wire["sent"]] == ["anthropic"]
    for never in privacy.NEVER_SEND:
        with pytest.raises(ProviderError):
            route(never)
    assert len(wire["sent"]) == 1


def test_an_invalid_request_is_not_repeated_elsewhere(wire):
    wire["anthropic"] = [(400, {})]
    with pytest.raises(ProviderError):
        route()
    assert len(wire["sent"]) == 1


def test_the_circuit_opens_and_closes(wire):
    wire["anthropic"] = [(500, {})] * model_router.OPEN_AFTER
    wire["xai"] = [grok_reply([CALL])] * (model_router.OPEN_AFTER + 1)
    for _ in range(model_router.OPEN_AFTER + 1):
        assert route()[1] == "xai"
    assert sum(s[0] == "anthropic" for s in wire["sent"]) == model_router.OPEN_AFTER
    q("UPDATE agent_provider_health SET opened_until = now() - interval '1 second'")
    wire["anthropic"] = [claude_reply([USE])]
    assert route()[1] == "anthropic" and model_router.health("anthropic")["failures"] == 0


def test_a_reviewer_prefers_the_other_provider_and_switches_hold(wire):
    wire["xai"] = [grok_reply([CALL])]
    assert route(avoid="anthropic")[1] == "xai"
    policy_engine.set_switch(1, "provider", "xai", True, user=user(), reason="Testing")
    wire["anthropic"] = [claude_reply([USE])]
    assert route(avoid="anthropic")[1] == "anthropic"


def test_no_key_means_no_model_and_a_person_is_asked(monkeypatch):
    monkeypatch.setenv("AGENT_MOCK_PROVIDER", "false")
    user()
    task = submit()
    drain()
    assert state(task["task_id"]) in ("needs_human", "failed")
    assert any("No model provider key" in p for p in config.problems())


# ---------------------------------------------------------------- money

def test_costs_follow_published_rates():
    million = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    assert cost_manager.cost("anthropic", "claude-opus-5-6", million) == (Decimal("24.0"), "estimated")
    cached = Usage(input_tokens=1_000_000, cached_tokens=1_000_000)
    assert cost_manager.cost("anthropic", "claude-opus-5-6", cached)[0] == Decimal("0.2")
    long = Usage(input_tokens=200_000)
    assert cost_manager.cost("anthropic", "claude-haiku-5-5", long)[0] == Decimal("0.1")
    assert cost_manager.cost("xai", "grok-unheard-of", million) == (None, "unknown")
    assert cost_manager.charged("xai", "grok-unheard-of", million) == Decimal("48.0")
    for provider in ("anthropic", "xai"):
        for tier in config.TIERS:
            assert cost_manager.rate(config.model_for(provider, tier)), (provider, tier)


@pytest.mark.parametrize("model,basis", [("claude-opus-5-6", "estimated"), ("grok-unheard-of", "unknown")])
def test_the_daily_limit_stops_the_next_call_even_for_an_unpriced_model(monkeypatch, model, basis):
    value = Decimal("2.4") if basis == "estimated" else None
    q("""INSERT INTO agent_provider_usage (org_id, agent_key, department, purpose, provider, model, tier, ok,
           input_tokens, output_tokens, latency_ms, cost_usd, cost_basis, data_class, redaction_version)
         VALUES (1, 'qa_test_strategy', 'qa', 'test', 'xai', %s, 'fast', true, 100000, 100000, 1, %s, %s,
                 'internal', '1')""", (model, value, basis))
    user()
    task = submit()
    monkeypatch.setenv("AGENT_DAILY_BUDGET_USD", "2")
    with pytest.raises(cost_manager.BudgetExceeded, match="company's daily"):
        cost_manager.check(org_id=1, run={"cost_usd": Decimal(0)}, definition=registry.get(1, "chief_of_staff"),
                           task=one("SELECT * FROM agent_tasks WHERE task_id = %s", (task["task_id"],)))
