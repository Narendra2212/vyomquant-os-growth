"""Runtime settings, read from the environment on each call so a change in Settings applies.

Every default is the safe one: runtime off, execution off, every external action approved by a
person, no deploys, no money, no trading.
"""
from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation

TIERS = ("fast", "balanced", "reasoning", "independent_review")

#: name -> (default, minimum, maximum). A value outside the range is reported by `problems()` and
#: clamped, so a typo cannot remove a limit.
INTS: dict[str, tuple[int, int, int]] = {
    "AGENT_MAX_CONCURRENCY": (4, 1, 32),
    "AGENT_MAX_CHILD_DEPTH": (3, 0, 6),
    "AGENT_MAX_CHILDREN_PER_TASK": (8, 0, 25),
    "AGENT_MAX_TOOL_CALLS_PER_RUN": (20, 1, 100),
    "AGENT_MAX_STEPS_PER_RUN": (20, 1, 100),
    "AGENT_DEFAULT_TASK_TIMEOUT_SECONDS": (900, 30, 7200),
    "AGENT_APPROVAL_TTL_HOURS": (48, 1, 336),
    "AGENT_MAX_ATTEMPTS": (3, 1, 10),
    "AGENT_RETENTION_DAYS": (180, 30, 3650),
}
MONEY: dict[str, str] = {
    "AGENT_DAILY_BUDGET_USD": "5.00",
    "AGENT_MONTHLY_BUDGET_USD": "50.00",
    "AGENT_DEFAULT_RUN_BUDGET_USD": "0.50",
}
FLAGS: dict[str, bool] = {
    "AGENT_RUNTIME_ENABLED": False,
    "AGENT_EXECUTION_ENABLED": False,
    "AGENT_SCHEDULES_ENABLED": False,
    "AGENT_REQUIRE_APPROVAL_FOR_EXTERNAL_ACTIONS": True,
    "AGENT_ALLOW_STAGING_DEPLOY": False,
    "AGENT_ALLOW_PRODUCTION_DEPLOY": False,
    "AGENT_ALLOW_FINANCIAL_MUTATIONS": False,
    "AGENT_ALLOW_TRADING_MUTATIONS": False,
    "AGENT_MOCK_PROVIDER": False,
}
MODELS: dict[str, str] = {
    "ANTHROPIC_DEFAULT_FAST_MODEL": "claude-haiku-5-5",
    "ANTHROPIC_DEFAULT_BALANCED_MODEL": "claude-sonnet-5-6",
    "ANTHROPIC_DEFAULT_REASONING_MODEL": "claude-opus-5-6",
    "XAI_DEFAULT_FAST_MODEL": "grok-4.20-0309-non-reasoning",
    "XAI_DEFAULT_BALANCED_MODEL": "grok-4.3",
    "XAI_DEFAULT_REASONING_MODEL": "grok-4.7",
}
#: Which data classes may be sent to which provider, after redaction. Credentials and regulated
#: data are refused for every provider in privacy.py whatever these say.
DATA_CLASSES: dict[str, str] = {
    "AGENT_ANTHROPIC_DATA_CLASSES": "public,internal,confidential,customer_sensitive,financial",
    "AGENT_XAI_DATA_CLASSES": "public,internal,confidential",
}


def _raw(name: str) -> str:
    return os.getenv(name, "").strip()


def flag(name: str) -> bool:
    raw = _raw(name).lower()
    if not raw:
        return FLAGS[name]
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return FLAGS[name]  # unreadable: the safe default, and problems() says so


def integer(name: str) -> int:
    default, low, high = INTS[name]
    try:
        value = int(_raw(name) or default)
    except ValueError:
        return default
    return max(low, min(high, value))


def money(name: str) -> Decimal:
    try:
        value = Decimal(_raw(name) or MONEY[name])
    except InvalidOperation:
        return Decimal(MONEY[name])
    return value if value.is_finite() and value >= 0 else Decimal(MONEY[name])


def model_for(provider: str, tier: str) -> str:
    """`independent_review` uses the reasoning model; the router picks a different provider."""
    slot = "reasoning" if tier == "independent_review" else tier
    name = f"{provider.upper()}_DEFAULT_{slot.upper()}_MODEL"
    return _raw(name) or MODELS[name]


def data_classes(provider: str) -> frozenset[str]:
    if provider == "mock":
        return frozenset(DATA_CLASSES["AGENT_ANTHROPIC_DATA_CLASSES"].split(","))
    name = f"AGENT_{provider.upper()}_DATA_CLASSES"
    return frozenset(p.strip() for p in (_raw(name) or DATA_CLASSES[name]).split(",") if p.strip())


def runtime_enabled() -> bool:
    return flag("AGENT_RUNTIME_ENABLED")


def execution_enabled() -> bool:
    return runtime_enabled() and flag("AGENT_EXECUTION_ENABLED")


def problems() -> list[str]:
    """Settings that could not be used as written. Names and ranges only, never a value."""
    out = []
    for name, (_, low, high) in INTS.items():
        raw = _raw(name)
        if raw and not (raw.lstrip("-").isdigit() and low <= int(raw) <= high):
            out.append(f"{name} must be a whole number from {low} to {high}.")
    for name in MONEY:
        raw = _raw(name)
        if raw:
            try:
                ok = Decimal(raw).is_finite() and Decimal(raw) >= 0
            except InvalidOperation:
                ok = False
            if not ok:
                out.append(f"{name} must be a non-negative amount in US dollars.")
    for name in FLAGS:
        raw = _raw(name).lower()
        if raw and raw not in ("1", "0", "true", "false", "yes", "no", "on", "off"):
            out.append(f"{name} must be true or false; the safe default is in use.")
    if money("AGENT_DAILY_BUDGET_USD") > money("AGENT_MONTHLY_BUDGET_USD"):
        out.append("AGENT_DAILY_BUDGET_USD is larger than AGENT_MONTHLY_BUDGET_USD.")
    if flag("AGENT_EXECUTION_ENABLED") and not flag("AGENT_RUNTIME_ENABLED"):
        out.append("AGENT_EXECUTION_ENABLED has no effect until AGENT_RUNTIME_ENABLED is true.")
    if execution_enabled() and not flag("AGENT_MOCK_PROVIDER") and not any(
            _raw(k) for k in ("ANTHROPIC_API_KEY", "XAI_API_KEY")):
        out.append("No model provider key is set; only deterministic steps can run.")
    return out
