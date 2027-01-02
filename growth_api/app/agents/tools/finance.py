"""The ledger this application holds, compared and totalled in code. Nothing here moves money."""
from __future__ import annotations

from datetime import date, timedelta

from ... import saaslink
from ...db import q
from ..schemas import i, obj
from ..tool_registry import Context, Tool, register, status, get
from .common import home_org, now, plain


def ledger(days: int) -> dict:
    payments = q("""SELECT currency, count(*) AS payments, sum(amount_minor) AS gross_minor,
                           count(*) FILTER (WHERE refunded_at IS NOT NULL) AS refunded,
                           sum(amount_minor) FILTER (WHERE refunded_at IS NOT NULL) AS refunded_minor
                    FROM payments WHERE paid_at >= now() - make_interval(days => %s)
                    GROUP BY currency ORDER BY currency""", (days,))
    commissions = q("""SELECT amount_currency AS currency, status, count(*) AS n,
                              sum(amount_minor) AS minor FROM commissions
                       WHERE created_at >= now() - make_interval(days => %s)
                       GROUP BY amount_currency, status ORDER BY 1, 2""", (days,))
    payouts = q("""SELECT currency, status, count(*) AS n, sum(net_minor) AS net_minor FROM payouts
                   GROUP BY currency, status ORDER BY 1, 2""")
    return plain({"payments": payments, "commissions": commissions, "payouts": payouts})


def _ledger(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    days = args.get("days", 30)
    return {"ledger": ledger(days), "window": f"last {days} days", "unit": "minor currency units",
            "source": "payments, commissions, payouts", "read_at": now()}


def _costs(ctx: Context, args: dict) -> dict:
    days = args.get("days", 30)
    agents = q("""SELECT provider, sum(cost_usd) AS usd, count(*) AS calls,
                         count(*) FILTER (WHERE cost_usd IS NULL) AS unpriced
                  FROM agent_provider_usage WHERE org_id = %s AND cost_basis <> 'mock'
                    AND created_at >= now() - make_interval(days => %s)
                  GROUP BY provider""", (ctx.org_id, days))
    creative = q("""SELECT provider, currency, sum(estimated_cost) AS estimated,
                           sum(confirmed_cost) AS confirmed FROM creative_provider_usage
                    WHERE org_id = %s AND created_at >= now() - make_interval(days => %s)
                    GROUP BY provider, currency""", (ctx.org_id, days))
    return {"known_costs": plain({"agent_models": agents, "creative_providers": creative}),
            "window": f"last {days} days",
            "gaps": ["Hosting, salaries, software, tax and bank balances have no connected source. "
                     "Cash flow and profit cannot be computed."]}


def _divergences(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    rows = q("""SELECT id, measure, range_start, range_end, saas_value, growth_value, currency,
                       observed_at FROM reconciliation_divergences WHERE resolved_at IS NULL
                ORDER BY id DESC LIMIT %s""", (args.get("limit", 50),))
    return {"divergences": plain(rows)}


def _reconcile(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    end = date.today()
    report = saaslink.reconcile(saaslink.Range(end - timedelta(days=args.get("days", 7)), end))
    return {"report": plain(report.as_dict()),
            "compared": bool(set(report.measures_examined) - {"delivery_lag"})}


def match(gateway: list[dict], books: list[dict]) -> dict:
    """Pair gateway payments with ledger rows by id and compare amount, currency and refund."""
    captured = {p["payment_id"]: p for p in gateway if p["status"] in ("captured", "refunded")}
    held = {b["payment_id"]: b for b in books}
    wrong = []
    for key in sorted(captured.keys() & held.keys()):
        g, b = captured[key], held[key]
        if (g["amount_minor"], g["currency"]) != (b["amount_minor"], str(b["currency"]).strip()):
            wrong.append({"payment_id": key, "problem": "amount or currency differs",
                          "gateway": f"{g['amount_minor']} {g['currency']}",
                          "ledger": f"{b['amount_minor']} {str(b['currency']).strip()}"})
        elif (g["status"] == "refunded") != (b["refunded_at"] is not None):
            wrong.append({"payment_id": key, "problem": "refund state differs",
                          "gateway": g["status"],
                          "ledger": "refunded" if b["refunded_at"] else "paid"})
    return {"matched": len(captured.keys() & held.keys()) - len(wrong), "mismatched": wrong,
            "missing_in_ledger": sorted(captured.keys() - held.keys()),
            "missing_at_gateway": sorted(held.keys() - captured.keys())}


def compare_gateway(days: int) -> dict:
    from . import razorpay

    gateway, complete = razorpay.payments(days)
    books = q("""SELECT payment_id, amount_minor, currency, refunded_at FROM payments
                 WHERE paid_at >= now() - make_interval(days => %s)""", (days,))
    return {**match(gateway, books), "complete": complete}


def _match(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    return {"result": compare_gateway(args.get("days", 7)), "window": f"last {args.get('days', 7)} days"}


_days = i(low=1, high=365)
for tool in (
    Tool("finance.ledger_summary", "Payments, refunds, commissions and payouts by currency, in minor "
                                   "units.", obj((), days=_days),
         {"ledger": "object", "window": "string", "unit": "string", "source": "string",
          "read_at": "string"}, _ledger, "finance", data_class="financial"),
    Tool("finance.known_costs", "The costs this system can see, and what it cannot.",
         obj((), days=_days), {"known_costs": "object", "window": "string", "gaps": "array"}, _costs,
         "finance", data_class="financial"),
    Tool("finance.list_divergences", "Open differences between the SaaS and this ledger.",
         obj((), limit=i(low=1, high=200)), {"divergences": "array"}, _divergences, "finance",
         data_class="financial"),
    Tool("finance.compare_saas", "Compare this ledger with the SaaS's read-only views and record the "
                                 "differences. Corrects nothing.",
         obj((), days=i(low=1, high=92)), {"report": "object", "compared": "boolean"}, _reconcile,
         "finance", mutates=True, min_autonomy=1, data_class="financial", timeout_seconds=90,
         per_hour=12),
    Tool("finance.compare_gateway", "Match Razorpay payments to this ledger by id, amount, currency "
                                    "and refund state.",
         obj((), days=i(low=1, high=90)), {"result": "object", "window": "string"}, _match, "finance",
         external=True, scopes=("razorpay:read",), data_class="financial", per_hour=12,
         timeout_seconds=90, requires=("RAZORPAY_READ_KEY_ID", "RAZORPAY_READ_KEY_SECRET")),
):
    register(tool)


def gateway_connected() -> bool:
    tool = get("finance.compare_gateway")
    return tool is not None and status(tool) == "available"
