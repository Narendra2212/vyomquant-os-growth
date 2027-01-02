"""Steps run by code. Same tools, same limits, same checks as a model step, and no model.

A handler is `f(ctx, task, call) -> outcome`, where `call(tool, args)` returns the tool's result or
`{"unavailable": reason}`. A source that could not be read makes the result partial and is named.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ...db import q
from .. import observability
from ..tool_registry import Context
from ..tools.common import plain

Call = Callable[..., dict[str, Any]]
HANDLERS: dict[str, Callable[[Context, dict, Call], dict[str, Any]]] = {}


def handler(fn):
    HANDLERS[fn.__name__] = fn
    return fn


def outcome(task: dict, summary: str, *, tools: list[str], gaps: list[str] = (), data: Any = None,
            facts: list[tuple[str, str]] = (), flags: list[str] = (),
            evidence: list[dict] | None = None) -> dict[str, Any]:
    """A result in the shape every task returns. Any gap makes it partial."""
    found = evidence if evidence is not None else [
        {"claim": "The figures in this result", "kind": "tool_result", "reference": t} for t in tools]
    done = not gaps
    return {
        "status": "completed" if done and found else "partial", "summary": summary[:4000],
        "criteria": [{"criterion": c[:400], "met": done,
                      "evidence": "Computed by code." if done else "; ".join(gaps)[:600]}
                     for c in task["acceptance"]],
        "evidence": found[:40],
        "statements": [{"text": text[:800], "kind": "fact", "source": source[:300]}
                       for text, source in facts][:30]
        + [{"text": g[:800], "kind": "not_available", "source": ""} for g in gaps][:10],
        "recommendations": [], "flags": list(flags), "data": plain(data)}


def _got(result: dict, gaps: list[str], what: str) -> bool:
    if "unavailable" in result:
        gaps.append(f"{what}: {result['unavailable']}")
        return False
    return True


@handler
def rollup(ctx: Context, task: dict, call: Call) -> dict:
    """Sum up a workflow from the states of its steps."""
    from ..orchestrator import children

    kids = children(task["task_id"])
    ran = [k for k in kids if not (k["state"] == "cancelled" and k["state_reason"].startswith("Not "))]
    good = [k for k in ran if k["state"] == "completed"]
    gaps = [f"{k['title']} (#{k['task_id']}): {k['state'].replace('_', ' ')}. {k['state_reason']}"[:300]
            for k in ran if k["state"] != "completed"]
    lines = [f"{k['title'].split(': ')[-1]}: {(k['outcome'] or {}).get('summary', '')}"[:700]
             for k in good]
    text = f"{len(good)} of {len(ran)} steps completed." + ("\n" + "\n".join(lines) if lines else "")
    result = outcome(task, text, tools=[], gaps=gaps, data={
        "steps": [{"step": k["step_key"], "task_id": k["task_id"], "state": k["state"]} for k in kids]},
        evidence=[{"claim": k["title"][:400], "kind": "child_task", "reference": f"task:{k['task_id']}"}
                  for k in good])
    result["recommendations"] = [r for k in good for r in (k["outcome"] or {}).get(
        "recommendations", [])][:15]
    return result


@handler
def alert_owners(ctx: Context, task: dict, call: Call) -> dict:
    what = str(task["inputs"].get("what") or task["inputs"].get("report") or "See the task.")
    sent = call("company.notify_owner", {"title": task["title"][:150],
                                         "body": f"A review has started. Reported: {what}"[:1500]})
    gaps: list[str] = []
    if _got(sent, gaps, "Notification") and not sent["recipients"]:
        gaps.append("No owner or admin account received the notification.")
    return outcome(task, "The owners and admins were notified in Growth OS." if not gaps
                   else "The notification did not reach anyone.", tools=["company.notify_owner"],
                   gaps=gaps)


@handler
def reconcile(ctx: Context, task: dict, call: Call) -> dict:
    days = min(90, max(1, int(task["inputs"].get("days") or 7)))
    gaps: list[str] = []
    used: list[str] = []
    facts: list[tuple[str, str]] = []
    found = 0
    data: dict[str, Any] = {"days": days}
    saas = call("finance.compare_saas", {"days": days})
    if _got(saas, gaps, "SaaS comparison"):
        used.append("finance.compare_saas")
        data["saas"] = saas["report"]
        if saas["compared"]:
            diffs = [d for d in saas["report"]["divergences"] if not d["measure"].startswith("delivery_lag")]
            found += len(diffs)
            facts.append((f"{len(diffs)} measures differ between the SaaS and the ledger over "
                          f"{days} days.", "finance.compare_saas"))
            facts += [(f"{d['measure']}: SaaS {d['saas_value']}, ledger {d['growth_value']}",
                       "finance.compare_saas") for d in diffs[:15]]
        else:
            gaps.append("The SaaS figures could not be read, so nothing was compared with them.")
    gateway = call("finance.compare_gateway", {"days": days})
    if _got(gateway, gaps, "Gateway comparison"):
        used.append("finance.compare_gateway")
        data["gateway"] = result = gateway["result"]
        wrong = (len(result["mismatched"]) + len(result["missing_in_ledger"])
                 + len(result["missing_at_gateway"]))
        found += wrong
        facts.append((f"{result['matched']} payments match Razorpay and {wrong} do not.",
                      "finance.compare_gateway"))
        if not result["complete"]:
            gaps.append("Razorpay returned more payments than were read, so the match is incomplete.")
    flag = "differences" if found else "clean" if used and not gaps else "not_compared"
    words = {"differences": f"{found} differences were found.",
             "clean": "No difference was found in the sources compared.",
             "not_compared": "The comparison is incomplete, so this is not a clean result."}
    return outcome(task, words[flag], tools=used, gaps=gaps, facts=facts, data=data, flags=[flag])


@handler
def activation(ctx: Context, task: dict, call: Call) -> dict:
    days = min(365, max(1, int(task["inputs"].get("days") or 30)))
    gaps: list[str] = []
    result = call("metrics.activation", {"days": days})
    if not _got(result, gaps, "Activation"):
        return outcome(task, "Activation could not be measured.", tools=[], gaps=gaps)
    if result["gap"]:
        gaps.append(result["gap"])
    s = result["stages"]
    return outcome(task, f"Of {s['signed_up']} accounts that signed up in {days} days, "
                         f"{s['backtest_run']} ran a backtest, {s['paper_deployed']} started a paper "
                         f"strategy and {s['subscribed']} subscribed.",
                   tools=["metrics.activation"], gaps=gaps, data=result,
                   facts=[(f"{k.replace('_', ' ')}: {v}", "metrics.activation") for k, v in s.items()])


@handler
def churn_signals(ctx: Context, task: dict, call: Call) -> dict:
    gaps: list[str] = []
    result = call("metrics.churn_signals", {"limit": 100})
    if not _got(result, gaps, "Churn signals"):
        return outcome(task, "Churn signals could not be read.", tools=[], gaps=gaps)
    groups: dict[str, int] = {}
    for row in result["customers"]:
        groups[row["signal"]] = groups.get(row["signal"], 0) + 1
    return outcome(task, f"{len(result['customers'])} subscribers show a churn signal."
                         + (" The list stops at 100." if len(result["customers"]) == 100 else ""),
                   tools=["metrics.churn_signals"], data={"groups": groups, **result},
                   facts=[(f"{k}: {n}", "metrics.churn_signals") for k, n in groups.items()],
                   flags=["at_risk" if groups else "none"])


def describe(metric: dict) -> str:
    """One metric in words. A missing figure says so."""
    if metric["value"] is None:
        return f"{metric['label']}: not available. {metric['gap']}"
    text = f"{metric['label']}: {metric['value']} ({metric['unit']}, {metric['window']})"
    if metric["denominator"] is not None:
        text += f", of {metric['denominator']}"
    return text + (f". {metric['gap']}" if metric["gap"] else "")


@handler
def company_figures(ctx: Context, task: dict, call: Call) -> dict:
    gaps: list[str] = []
    days = 1 if task["source"].endswith("daily_briefing") else 7
    result = call("metrics.company", {"days": days})
    if not _got(result, gaps, "Company figures"):
        return outcome(task, "Company figures could not be read.", tools=[], gaps=gaps)
    known = [m for m in result["metrics"] if m["value"] is not None]
    missing = [m for m in result["metrics"] if m["value"] is None]
    made = outcome(task, f"{len(known)} figures were read and {len(missing)} are not available.",
                   tools=["metrics.company"], data=result,
                   facts=[(describe(m), m["source"]) for m in known])
    # A missing source is reported, and does not make the reading itself incomplete.
    made["statements"] += [{"text": describe(m)[:800], "kind": "not_available",
                            "source": m["source"][:300]} for m in missing]
    return made


@handler
def work_status(ctx: Context, task: dict, call: Call) -> dict:
    gaps: list[str] = []
    people = call("company.list_human_tasks", {"limit": 50})
    agents = q("""SELECT state, count(*) AS n FROM agent_tasks WHERE org_id = %s
                  AND finished_at IS NULL GROUP BY state""", (ctx.org_id,))
    waiting = call("company.list_tasks", {"state": "needs_human", "limit": 50})
    _got(people, gaps, "Team tasks")
    _got(waiting, gaps, "Agent tasks")
    late = [t for t in people.get("tasks", []) if t["overdue"]]
    states = {r["state"]: r["n"] for r in agents}
    used = [name for name, r in (("company.list_human_tasks", people), ("company.list_tasks", waiting))
            if "unavailable" not in r]
    return outcome(task, f"{len(late)} team tasks are overdue. {states.get('needs_human', 0)} agent "
                         f"tasks need a person and {states.get('awaiting_approval', 0)} wait for "
                         "approval.", tools=used, gaps=gaps,
                   data={"overdue": late, "agent_states": states,
                         "needs_human": waiting.get("tasks", [])},
                   facts=[(f"Overdue: {t['title']} (#{t['id']})", "company.list_human_tasks")
                          for t in late[:15]])


@handler
def platform_status(ctx: Context, task: dict, call: Call) -> dict:
    gaps: list[str] = []
    used, facts, data = [], [], {}
    growth = call("ops.growth_health")
    if _got(growth, gaps, "Growth OS health"):
        used.append("ops.growth_health")
        data["growth"] = growth["health"]
        facts.append((f"Growth OS has {growth['health']['stuck_jobs']} stuck jobs.",
                      "ops.growth_health"))
    product = call("saas.platform_health")
    if _got(product, gaps, "Product health"):
        used.append("saas.platform_health")
        data["product"] = product["data"]
        facts.append((f"Product status: {product['data'].get('status')} at {product['as_of']}.",
                      "saas.platform_health"))
    return outcome(task, "Platform health was read." if not gaps
                   else "Platform health was read in part.", tools=used, gaps=gaps, facts=facts,
                   data=data)


@handler
def finance_status(ctx: Context, task: dict, call: Call) -> dict:
    gaps: list[str] = []
    used, facts, data = [], [], {}
    ledger = call("finance.ledger_summary", {"days": 7})
    if _got(ledger, gaps, "Ledger"):
        used.append("finance.ledger_summary")
        data["ledger"] = ledger["ledger"]
        for p in ledger["ledger"]["payments"]:
            facts.append((f"{p['payments']} payments totalling {p['gross_minor']} minor units of "
                          f"{p['currency'].strip()}, {p['refunded']} refunded, last 7 days.",
                          "payments"))
        if not ledger["ledger"]["payments"]:
            facts.append(("No payment was recorded in the last 7 days.", "payments"))
    costs = call("finance.known_costs", {"days": 7})
    if _got(costs, gaps, "Costs"):
        used.append("finance.known_costs")
        data["costs"] = costs["known_costs"]
    open_items = call("finance.list_divergences", {"limit": 50})
    if _got(open_items, gaps, "Open differences"):
        used.append("finance.list_divergences")
        data["open_differences"] = open_items["divergences"]
        facts.append((f"{len(open_items['divergences'])} reconciliation differences are open.",
                      "reconciliation_divergences"))
    made = outcome(task, "Finance figures were read." if not gaps else "Finance figures were read in "
                                                                       "part.",
                   tools=used, gaps=gaps, facts=facts, data=data)
    made["statements"] += [{"text": g, "kind": "not_available", "source": "finance.known_costs"}
                           for g in costs.get("gaps", [])]
    return made


@handler
def agent_figures(ctx: Context, task: dict, call: Call) -> dict:
    gaps: list[str] = []
    listed = call("company.list_tasks", {"limit": 50})
    _got(listed, gaps, "Agent tasks")
    found = observability.performance(ctx.org_id, 7)
    spend = observability.usage(ctx.org_id, 7)
    t = found["tasks"]
    return outcome(task, f"In 7 days {t['completed']} agent tasks completed, {t['failed']} failed and "
                         f"{t['needs_human']} need a person.", tools=["company.list_tasks"], gaps=gaps,
                   data={"performance": found, "spend": spend["by_model"]},
                   facts=[(f"{a['agent_key']}: {a['tasks']} tasks, {a['completed']} completed, "
                           f"{a['failed']} failed, ${a['spent_usd']:.4f}", "agent_tasks")
                          for a in found["agents"][:20]])
