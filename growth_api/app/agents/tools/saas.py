"""The product, read through its signed contract. Nothing here can change anything in the SaaS."""
from __future__ import annotations

from ..schemas import i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from . import saas_client
from .common import home_org, pseudonym


def _read(path: str, field: str = "data"):
    def handler(ctx: Context, args: dict) -> dict:
        home_org(ctx)
        reply = saas_client.request(path, args)
        return {"data": reply[field], "as_of": reply["as_of"], "gaps": reply.get("gaps", [])}
    return handler


_RETURNS = {"data": "object", "as_of": "string", "gaps": "array"}
_UUID = r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


def _account(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    reply = saas_client.request(f"/accounts/{args['account_id']}")
    return {"data": reply["data"], "as_of": reply["as_of"], "gaps": reply.get("gaps", [])}


def _ticket(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    reply = saas_client.request(f"/support/tickets/{args['ticket_id']}")
    return {"data": reply["data"], "as_of": reply["as_of"], "gaps": reply.get("gaps", [])}


def _lookup(ctx: Context, args: dict) -> dict:
    """Pseudonym to account id. The address goes only to the SaaS, which already holds it."""
    from ...db import q

    home_org(ctx)
    for row in q("SELECT DISTINCT user_email FROM product_events"):
        if pseudonym(row["user_email"]) == args["customer"]:
            reply = saas_client.request("/accounts/lookup", payload={"email": row["user_email"]})
            return {"data": reply["data"], "as_of": reply["as_of"], "gaps": reply.get("gaps", [])}
    raise ToolFailure("not_found", "No customer has that reference.")


def _tool(key: str, purpose: str, path: str, owner: str, args: dict | None = None, **kw) -> None:
    register(Tool(key, purpose, args or obj(()), _RETURNS, kw.pop("handler", None) or _read(path),
                  owner, scopes=("saas:read",), external=True, requires=saas_client.REQUIRES, **kw))


_hours = i("Window in hours", low=1, high=720)
_tool("saas.platform_health", "Product health: database, cache and worker checks.",
      "/platform/health", "devops")
_tool("saas.subscription_summary", "Subscriptions by plan and state.", "/subscriptions/summary",
      "finance", data_class="financial")
_tool("saas.connection_summary", "Exchange connections by exchange. Counts only, never keys.",
      "/connections/summary", "trading_operations", data_class="confidential")
_tool("saas.deployment_summary", "Strategy deployments by status, with recent errors and stale ticks.",
      "/deployments/summary", "trading_operations", obj((), hours=_hours),
      data_class="confidential", untrusted=True)
_tool("saas.risk_summary", "Risk-rule violations by rule.", "/risk/summary", "trading_operations",
      obj((), hours=_hours), data_class="confidential")
_tool("saas.payment_events", "Payment webhook processing: counts by status and stuck events.",
      "/payments/events", "finance", obj((), hours=_hours), data_class="financial")
_tool("saas.activation_summary", "Activation milestones reached.", "/activation/summary",
      "customer_success", obj((), hours=_hours))
_tool("saas.list_tickets", "Support tickets: id, subject, category, priority and status.",
      "/support/tickets", "support",
      obj((), status=s(max=30), limit=i(low=1, high=50)), data_class="customer_sensitive",
      customer_sensitive=True, untrusted=True)
_tool("saas.read_ticket", "One support ticket with its text.", "", "support",
      obj(("ticket_id",), ticket_id=s(max=36, pattern=_UUID)), handler=_ticket,
      data_class="customer_sensitive", customer_sensitive=True, untrusted=True)
_tool("saas.find_account", "The SaaS account id for a cust_ reference.", "", "support",
      obj(("customer",), customer=s(max=40, pattern=r"cust_[0-9a-f]{12}")), handler=_lookup,
      data_class="customer_sensitive", customer_sensitive=True)
_tool("saas.read_account", "One account's plan, state, connections and deployments. No contact "
                           "details, keys or balances.", "", "support",
      obj(("account_id",), account_id=s(max=36, pattern=_UUID)), handler=_account,
      data_class="customer_sensitive", customer_sensitive=True)
