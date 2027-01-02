"""Choose a model, call it, and fall back only where the data is allowed to go.

Retries of one provider belong to its SDK (two, with backoff). This module decides between
providers: circuit state, data class, and whether the failure is one another provider could survive.
A failure is raised, never papered over with text.
"""
from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

from ..db import one, q, tq, tx
from . import config, cost_manager, privacy, providers
from .providers.base import ProviderError, ProviderRequest, ProviderResponse, Usage

OPEN_AFTER = 4
OPEN_FOR = timedelta(minutes=5)
TIERS = config.TIERS


def order(policy: dict[str, Any], *, avoid: str | None = None) -> list[str]:
    """Providers to try. A reviewer prefers a provider other than the author's."""
    if config.flag("AGENT_MOCK_PROVIDER"):
        return ["mock"]
    wanted = [p for p in policy.get("providers", providers.NAMES) if p in providers.NAMES]
    if avoid in wanted and len(wanted) > 1:
        wanted = [p for p in wanted if p != avoid] + [avoid]
    return wanted


def health(provider: str) -> dict:
    return one("SELECT *, COALESCE(opened_until > now(), false) AS open FROM agent_provider_health "
               "WHERE provider = %s", (provider,)) or {"failures": 0, "open": False}


def _ok(provider: str) -> None:
    q("""INSERT INTO agent_provider_health (provider, last_ok_at) VALUES (%s, now())
         ON CONFLICT (provider) DO UPDATE SET failures = 0, opened_until = NULL, last_ok_at = now()""",
      (provider,))


def _failed(provider: str, code: str) -> None:
    q("""INSERT INTO agent_provider_health (provider, failures, last_error_at, last_error)
         VALUES (%s, 1, now(), %s)
         ON CONFLICT (provider) DO UPDATE SET failures = agent_provider_health.failures + 1,
           last_error_at = now(), last_error = EXCLUDED.last_error,
           opened_until = CASE WHEN agent_provider_health.failures + 1 >= %s THEN now() + %s END""",
      (provider, code, OPEN_AFTER, OPEN_FOR))


def complete(*, org_id: int, definition: dict, run: dict | None, task: dict | None, system: str,
             messages: list[dict], tools: list[dict], data_class: str, purpose: str,
             tier: str | None = None, redactions: int = 0, avoid: str | None = None,
             max_output_tokens: int | None = None) -> tuple[ProviderResponse, str]:
    """One model turn. Returns the response and the provider that gave it."""
    from . import policy_engine

    policy = definition["config"]["model_policy"]
    tier = tier or policy["tier"]
    if data_class in privacy.NEVER_SEND:
        raise ProviderError("data_class_refused",
                            f"{data_class.capitalize()} data is never sent to a model.")
    last = ProviderError("not_configured", "No model provider is configured.")
    for name in order(policy, avoid=avoid):
        if policy_engine.switch_on(org_id, "provider", name):
            last = ProviderError("not_configured", f"The {name} provider is switched off.")
            continue
        if not privacy.may_send(name, data_class):
            last = ProviderError("data_class_refused",
                                 f"Policy does not allow {data_class.replace('_', ' ')} data to "
                                 f"go to {name}.")
            continue
        provider = providers.get(name)
        if not provider.configured():
            continue
        if health(name)["open"]:
            last = ProviderError("circuit_open", f"{name} is failing; calls are paused.")
            continue
        model = "mock" if name == "mock" else config.model_for(name, tier)
        request = ProviderRequest(
            model=model, tier=tier, system=system, messages=messages, tools=tools,
            max_output_tokens=max_output_tokens or definition["config"]["limits"]["output_tokens"],
            timeout_seconds=float(definition["config"]["limits"]["timeout_seconds"]))
        started = time.monotonic()
        try:
            response = provider.complete(request)
        except ProviderError as exc:
            _record(org_id, definition, run, task, purpose, name, model, tier, exc.request_id, False,
                    exc.code, exc.usage or Usage(), started, data_class, redactions)
            if exc.code in ProviderError.UNHEALTHY:
                _failed(name, exc.code)
            last = exc
            if exc.code not in ProviderError.FALLBACK:
                raise
            continue
        _ok(name)
        _record(org_id, definition, run, task, purpose, name, response.model, tier,
                response.request_id, True, None, response.usage, started, data_class, redactions)
        return response, name
    raise last


def _record(org_id, definition, run, task, purpose, provider, model, tier, request_id, ok, code,
            usage: Usage, started: float, data_class: str, redactions: int) -> None:
    value, basis = cost_manager.cost(provider, model, usage)
    if not ok and usage == Usage():
        value = None if basis != "mock" else value
    with tx() as c:
        tq(c, """INSERT INTO agent_provider_usage (org_id, run_id, task_id, agent_key, department,
                   purpose, provider, model, tier, request_id, ok, error_code, input_tokens,
                   cached_tokens, cache_write_tokens, output_tokens, latency_ms, cost_usd, cost_basis,
                   data_class, redaction_version, redactions)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
           (org_id, run["id"] if run else None, task["task_id"] if task else None,
            definition["agent_key"], definition["department"], purpose, provider, model, tier,
            request_id[:200], ok, code, usage.input_tokens, usage.cached_tokens,
            usage.cache_write_tokens, usage.output_tokens, int((time.monotonic() - started) * 1000),
            value, basis, data_class, privacy.REDACTION_VERSION, redactions))
        if run and task:
            cost_manager.add(c, run_id=run["id"], task_id=task["task_id"],
                             amount=cost_manager.charged(provider, model, usage), usage=usage)
