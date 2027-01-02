"""What a model call costs, and whether the next one is allowed.

Spend is summed from `agent_provider_usage`, so a restart or a second process sees the same totals.
Cost is the provider's own figure when it reports one, an estimate from published rates otherwise,
and NULL when the model has no known rate. An unknown cost is charged to the budget at the highest
known rate: a model nobody priced must not be a way around the limit.
"""
from __future__ import annotations

from decimal import Decimal

from ..db import one, tq
from . import config
from .providers.base import Usage

#: USD per million tokens: input, cached input, output. Claude: platform.claude.com pricing, read
#: December 2026 (Haiku's cached rate is the standard tenth of input). Grok: llm._RATES.
CLAUDE_RATES: dict[str, tuple[float, float, float]] = {
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
    "claude-sonnet-5": (2.00, 0.20, 10.00),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
    "claude-sonnet-5-6": (2.00, 0.10, 10.00),
    "claude-opus-4-8": (5.00, 0.50, 25.00),
    "claude-opus-5": (5.00, 0.50, 25.00),
    "claude-opus-5-5": (4.00, 0.20, 20.00),
    "claude-opus-5-6": (4.00, 0.20, 20.00),
    "claude-fable-5-2": (8.00, 0.20, 40.00),
}
#: Haiku 5.5 charges five times as much for a prompt above this size.
_HAIKU_LONG = 100_000
_CACHE_WRITE = 1.25


class BudgetExceeded(RuntimeError):
    def __init__(self, scope: str):
        super().__init__(f"The {scope} budget is used up.")
        self.scope = scope


def rate(model: str) -> tuple[float, float, float] | None:
    from ..llm import _RATES

    return CLAUDE_RATES.get(model) or _RATES.get(model)


def cost(provider: str, model: str, usage: Usage) -> tuple[Decimal | None, str]:
    if provider == "mock":
        return Decimal("0.001"), "mock"
    if usage.provider_cost_usd is not None:
        return Decimal(str(round(usage.provider_cost_usd, 6))), "provider_reported"
    rates = rate(model)
    if rates is None:
        return None, "unknown"
    return _at(rates, usage, long=model == "claude-haiku-5-5"
               and usage.input_tokens > _HAIKU_LONG), "estimated"


def _at(rates: tuple[float, float, float], u: Usage, *, long: bool = False) -> Decimal:
    plain = max(0, u.input_tokens - u.cached_tokens - u.cache_write_tokens)
    total = (plain * rates[0] + u.cached_tokens * rates[1]
             + u.cache_write_tokens * rates[0] * _CACHE_WRITE + u.output_tokens * rates[2]) / 1e6
    return Decimal(str(round(total * (5 if long else 1), 6)))


def charged(provider: str, model: str, usage: Usage) -> Decimal:
    """What the budgets count."""
    value, _ = cost(provider, model, usage)
    return value if value is not None else _at(CLAUDE_RATES["claude-fable-5-2"], usage)


#: A row's cost for the daily and monthly limits: an unpriced call counts at the highest known rate.
_COUNTED = """CASE WHEN cost_basis = 'unknown'
                   THEN (input_tokens * 8.0 + output_tokens * 40.0) / 1e6
                   ELSE COALESCE(cost_usd, 0) END"""


def spent(org_id: int) -> dict[str, Decimal]:
    row = one(f"""SELECT COALESCE(sum({_COUNTED}) FILTER (WHERE created_at >= date_trunc('day', now())), 0) AS day,
                        COALESCE(sum({_COUNTED}), 0) AS month
                 FROM agent_provider_usage
                 WHERE org_id = %s AND created_at >= date_trunc('month', now())
                   AND cost_basis <> 'mock'""", (org_id,))
    return {"day": row["day"], "month": row["month"]}


def check(*, org_id: int, run: dict, task: dict, definition: dict) -> None:
    """Raise before a call that could start with any budget already spent."""
    limits = definition["config"]["limits"]
    if run["cost_usd"] >= Decimal(str(limits["usd"])):
        raise BudgetExceeded("run")
    if task["budget_usd"] > 0 and task["spent_usd"] >= task["budget_usd"]:
        raise BudgetExceeded("task")
    row = one(f"""SELECT
          COALESCE(sum({_COUNTED}) FILTER (WHERE agent_key = %s), 0) AS agent,
          COALESCE(sum({_COUNTED}) FILTER (WHERE department = %s), 0) AS department
        FROM agent_provider_usage WHERE org_id = %s AND created_at >= date_trunc('day', now())""",
              (definition["agent_key"], definition["department"], org_id))
    if row["agent"] >= Decimal(str(limits["daily_usd"])):
        raise BudgetExceeded("agent's daily")
    if row["department"] >= config.money("AGENT_DAILY_BUDGET_USD"):
        raise BudgetExceeded("department's daily")
    total = spent(org_id)
    if total["day"] >= config.money("AGENT_DAILY_BUDGET_USD"):
        raise BudgetExceeded("company's daily")
    if total["month"] >= config.money("AGENT_MONTHLY_BUDGET_USD"):
        raise BudgetExceeded("company's monthly")


def add(c, *, run_id: int, task_id: int, amount: Decimal, usage: Usage) -> None:
    """Charge a run, its task, and every ancestor, so a parent's budget covers its children."""
    tq(c, """UPDATE agent_runs SET cost_usd = cost_usd + %s, input_tokens = input_tokens + %s,
                    cached_tokens = cached_tokens + %s, output_tokens = output_tokens + %s
             WHERE id = %s""",
       (amount, usage.input_tokens, usage.cached_tokens, usage.output_tokens, run_id))
    tq(c, """WITH RECURSIVE up AS (
               SELECT task_id, parent_task_id FROM agent_tasks WHERE task_id = %s
               UNION SELECT a.task_id, a.parent_task_id FROM agent_tasks a
                     JOIN up ON a.task_id = up.parent_task_id)
             UPDATE agent_tasks SET spent_usd = spent_usd + %s
             WHERE task_id IN (SELECT task_id FROM up)""", (task_id, amount))
