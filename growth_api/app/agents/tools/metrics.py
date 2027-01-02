"""Company figures, computed here and never by a model.

Every metric names its source, window, denominator and freshness. A figure that cannot be read is
`value: null` with the reason in `gap`; zero is used only when zero was counted.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from ...db import one, q
from ..schemas import i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from .common import home_org, now, plain, pseudonym


def metric(key: str, label: str, value: Any, *, unit: str = "count", source: str, window: str,
           denominator: Any = None, fresh: Any = None, gap: str = "") -> dict[str, Any]:
    return plain({"key": key, "label": label, "value": value, "unit": unit, "source": source,
                  "window": window, "denominator": denominator, "fresh_as_of": fresh, "gap": gap})


def company(org_id: int, days: int = 7) -> list[dict[str, Any]]:
    """The figures behind the executive pages and reports."""
    window = f"last {days} days"
    since = datetime.now(timezone.utc) - timedelta(days=days)
    out: list[dict[str, Any]] = []
    from ...orgs import DEFAULT_ORG_ID

    if org_id == DEFAULT_ORG_ID:
        out += _customers(since, window) + _money(since, window)
    else:
        out.append(metric("customers", "Customer and payment figures", None, source="product_events",
                          window=window, gap="Held only for the home organisation."))
    posts = one("""SELECT count(*) FILTER (WHERE status = 'published' AND published_at >= %s) AS done,
                          count(*) FILTER (WHERE status = 'failed' AND updated_at >= %s) AS failed,
                          max(published_at) AS fresh
                   FROM social_platform_targets WHERE org_id = %s""", (since, since, org_id))
    out.append(metric("posts_published", "Posts published", posts["done"],
                      source="social_platform_targets", window=window, fresh=posts["fresh"]))
    out.append(metric("posts_failed", "Posts that failed to publish", posts["failed"],
                      source="social_platform_targets", window=window,
                      denominator=posts["done"] + posts["failed"], fresh=posts["fresh"]))
    search = one("""SELECT sum(clicks) AS clicks, sum(impressions) AS seen, max(day) AS fresh
                    FROM blog_search_days WHERE day >= %s::date""", (since,))
    out.append(metric("search_clicks", "Clicks from Google Search", search["clicks"],
                      source="Search Console via blog_search_days", window=window,
                      denominator=search["seen"], fresh=search["fresh"],
                      gap="" if search["fresh"] else "No Search Console data has been read."))
    work = one("""SELECT count(*) FILTER (WHERE state = 'completed' AND finished_at >= %s) AS done,
                         count(*) FILTER (WHERE state IN ('failed','expired') AND finished_at >= %s)
                           AS failed,
                         count(*) FILTER (WHERE state IN ('needs_human','awaiting_approval')) AS waiting,
                         max(updated_at) AS fresh
                  FROM agent_tasks WHERE org_id = %s""", (since, since, org_id))
    out.append(metric("agent_tasks_completed", "Agent tasks completed and verified", work["done"],
                      source="agent_tasks", window=window, denominator=work["done"] + work["failed"],
                      fresh=work["fresh"]))
    out.append(metric("agent_tasks_waiting", "Agent tasks waiting for a person", work["waiting"],
                      source="agent_tasks", window="now", fresh=work["fresh"]))
    spend = one("""SELECT sum(cost_usd) AS usd, count(*) AS calls,
                          count(*) FILTER (WHERE cost_usd IS NULL AND ok) AS unpriced,
                          max(created_at) AS fresh
                   FROM agent_provider_usage WHERE org_id = %s AND created_at >= %s
                     AND cost_basis <> 'mock'""", (org_id, since))
    out.append(metric("model_spend", "Model spend by agents", spend["usd"], unit="USD",
                      source="agent_provider_usage (mostly estimated from published rates)",
                      window=window, denominator=spend["calls"], fresh=spend["fresh"],
                      gap="No model calls in this window." if not spend["calls"] else
                          f"{spend['unpriced']} calls have no known rate." if spend["unpriced"]
                          else ""))
    return out


def _customers(since: datetime, window: str) -> list[dict[str, Any]]:
    fresh = one("SELECT max(occurred_at) AS at FROM product_events")["at"]
    if fresh is None:
        return [metric(key, label, None, source="product_events", window=window,
                       gap="The SaaS has not delivered any product events.")
                for key, label in (("signups", "New sign-ups"), ("subscribed", "New subscriptions"),
                                   ("cancelled", "Cancellations"))]
    stale = datetime.now(timezone.utc) - fresh > timedelta(days=2)
    gap = f"No event since {fresh:%d %b %Y}; this may be incomplete." if stale else ""
    counts = {r["event"]: r["n"] for r in q(
        """SELECT event, count(DISTINCT user_email) AS n FROM product_events
           WHERE occurred_at >= %s GROUP BY event""", (since,))}
    signups = counts.get("signed_up", 0)
    activated = one("""SELECT count(DISTINCT s.user_email) AS n FROM product_events s
                       JOIN product_events a ON a.user_email = s.user_email
                        AND a.event IN ('backtest_run', 'paper_deployed')
                       WHERE s.event = 'signed_up' AND s.occurred_at >= %s""", (since,))["n"]
    common = {"source": "product_events", "window": window, "fresh": fresh, "gap": gap}
    return [metric("signups", "New sign-ups", signups, **common),
            metric("activated", "New sign-ups who ran a backtest or paper strategy", activated,
                   denominator=signups, **common),
            metric("subscribed", "New subscriptions", counts.get("subscribed", 0), **common),
            metric("cancelled", "Cancellations", counts.get("cancelled", 0), **common)]


def _money(since: datetime, window: str) -> list[dict[str, Any]]:
    fresh = one("SELECT max(paid_at) AS at FROM payments")["at"]
    if fresh is None:
        return [metric("revenue", "Payments received", None, unit="money", source="payments",
                       window=window, gap="No payment has been recorded.")]
    out = []
    for row in q("""SELECT currency, count(*) AS n, sum(amount_minor) AS minor,
                           count(*) FILTER (WHERE refunded_at IS NOT NULL) AS refunds
                    FROM payments WHERE paid_at >= %s GROUP BY currency ORDER BY currency""",
                 (since,)):
        out.append(metric(f"revenue_{str(row['currency']).strip().lower()}",
                          f"Payments received ({str(row['currency']).strip()})",
                          row["minor"], unit=f"minor units of {str(row['currency']).strip()}",
                          source="payments", window=window, denominator=row["n"], fresh=fresh))
        out.append(metric(f"refunds_{str(row['currency']).strip().lower()}",
                          f"Refunded payments ({str(row['currency']).strip()})", row["refunds"],
                          source="payments", window=window, denominator=row["n"], fresh=fresh))
    return out or [metric("revenue", "Payments received", 0, source="payments", window=window,
                          fresh=fresh)]


def _company(ctx: Context, args: dict) -> dict:
    return {"metrics": company(ctx.org_id, args.get("days", 7)), "read_at": now()}


def _activation(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    days = args.get("days", 30)
    row = one("""WITH cohort AS (
                   SELECT user_email, min(occurred_at) AS at FROM product_events
                   WHERE event = 'signed_up' AND occurred_at >= now() - make_interval(days => %s)
                   GROUP BY user_email)
                 SELECT count(*) AS signed_up,
                   count(*) FILTER (WHERE EXISTS (SELECT 1 FROM product_events e
                     WHERE e.user_email = c.user_email AND e.event = 'backtest_run')) AS backtest_run,
                   count(*) FILTER (WHERE EXISTS (SELECT 1 FROM product_events e
                     WHERE e.user_email = c.user_email AND e.event = 'paper_deployed'))
                     AS paper_deployed,
                   count(*) FILTER (WHERE EXISTS (SELECT 1 FROM product_events e
                     WHERE e.user_email = c.user_email AND e.event = 'subscribed')) AS subscribed
                 FROM cohort c""", (days,))
    fresh = one("SELECT max(occurred_at) AS at FROM product_events")["at"]
    return {"cohort": f"accounts that signed up in the last {days} days", "stages": plain(row),
            "source": "product_events", "fresh_as_of": plain(fresh),
            "gap": "" if fresh else "No product events have been delivered."}


def stalled(days: int, limit: int) -> list[dict]:
    """Accounts that signed up and never ran anything, by pseudonym. No address leaves here."""
    rows = q("""SELECT s.user_email, min(s.occurred_at) AS signed_up_at,
                       (SELECT max(occurred_at) FROM product_events e
                         WHERE e.user_email = s.user_email) AS last_seen
                FROM product_events s
                WHERE s.event = 'signed_up' AND s.occurred_at >= now() - make_interval(days => %s)
                  AND s.occurred_at < now() - interval '24 hours'
                  AND NOT EXISTS (SELECT 1 FROM product_events e WHERE e.user_email = s.user_email
                                  AND e.event IN ('backtest_run','paper_deployed','subscribed'))
                GROUP BY s.user_email ORDER BY signed_up_at DESC LIMIT %s""", (days, limit))
    return [{"customer": pseudonym(r["user_email"]), "signed_up_at": r["signed_up_at"],
             "last_seen": r["last_seen"]} for r in rows]


def _stalled(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    return {"customers": plain(stalled(args.get("days", 14), args.get("limit", 30))),
            "source": "product_events", "definition": "signed up over 24 hours ago, no backtest, "
                                                      "paper deployment or subscription"}


def churn_signals(limit: int = 30) -> list[dict]:
    """Subscribers showing a stated signal. A rule list, so each row says exactly why it is here."""
    rows = q("""WITH subs AS (
                  SELECT user_email, max(occurred_at) FILTER (WHERE event = 'subscribed') AS since,
                         max(occurred_at) FILTER (WHERE event = 'cancelled') AS cancelled,
                         max(occurred_at) AS last_seen
                  FROM product_events GROUP BY user_email)
                SELECT user_email, since, last_seen, cancelled FROM subs
                WHERE since IS NOT NULL AND (
                  (cancelled > since AND cancelled > now() - interval '30 days')
                  OR (cancelled IS NULL OR cancelled < since) AND last_seen < now() - interval '14 days')
                ORDER BY last_seen LIMIT %s""", (limit,))
    return [{"customer": pseudonym(r["user_email"]), "subscribed_at": r["since"],
             "last_seen": r["last_seen"],
             "signal": "cancelled in the last 30 days" if r["cancelled"] and r["cancelled"] > r["since"]
             else "no activity for 14 days"} for r in rows]


def _churn(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    return {"customers": plain(churn_signals(args.get("limit", 30))), "source": "product_events",
            "method": "rules: cancelled within 30 days, or subscribed and inactive for 14 days"}


def _timeline(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    wanted = args["customer"]
    for row in q("SELECT DISTINCT user_email FROM product_events"):
        if pseudonym(row["user_email"]) == wanted:
            events = q("""SELECT event, occurred_at, props->>'plan' AS plan FROM product_events
                          WHERE user_email = %s ORDER BY occurred_at DESC LIMIT 60""",
                       (row["user_email"],))
            return {"events": plain(events), "source": "product_events"}
    raise ToolFailure("not_found", "No customer has that reference.")


def _content(ctx: Context, args: dict) -> dict:
    rows = q("""SELECT p.platform, p.target_id, i.title, p.percentile, p.basis, p.reach,
                       p.engagement, p.published_at, p.scored_at
                FROM content_performance p LEFT JOIN social_content_items i ON i.id = p.item_id
                WHERE p.org_id = %s AND (%s = '' OR p.platform = %s)
                  AND p.published_at >= now() - make_interval(days => %s)
                ORDER BY p.percentile DESC NULLS LAST LIMIT %s""",
             (ctx.org_id, args.get("platform", ""), args.get("platform", ""), args.get("days", 30),
              args.get("limit", 20)))
    return {"posts": plain(rows), "source": "content_performance",
            "gap": "" if rows else "No scored post in this window."}


def _search(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    days = args.get("days", 28)
    pages = q("""SELECT slug, sum(clicks) AS clicks, sum(impressions) AS impressions,
                        round(avg(position)::numeric, 1) AS position, max(day) AS fresh
                 FROM blog_search_days WHERE day >= current_date - %s::int
                 GROUP BY slug ORDER BY impressions DESC LIMIT %s""", (days, args.get("limit", 25)))
    queries = q("""SELECT query, sum(clicks) AS clicks, sum(impressions) AS impressions,
                          round(avg(position)::numeric, 1) AS position
                   FROM blog_search_queries GROUP BY query ORDER BY impressions DESC LIMIT 25""")
    return {"pages": plain(pages), "queries": plain(queries),
            "source": "Google Search Console, two to three days behind",
            "gap": "" if pages else "No Search Console data has been read."}


def forecast(values: list[float], ahead: int) -> dict:
    """Least-squares trend with a 95% prediction interval. Refuses on too little data."""
    n = len(values)
    if n < 8:
        return {"available": False, "gap": f"{n} data points; at least 8 are needed."}
    mean_x, mean_y = (n - 1) / 2, sum(values) / n
    sxx = sum((x - mean_x) ** 2 for x in range(n))
    slope = sum((x - mean_x) * (y - mean_y) for x, y in enumerate(values)) / sxx
    base = mean_y - slope * mean_x
    spread = math.sqrt(sum((y - base - slope * x) ** 2 for x, y in enumerate(values)) / (n - 2))
    points = []
    for step in range(1, ahead + 1):
        x = n - 1 + step
        half = 1.96 * spread * math.sqrt(1 + 1 / n + (x - mean_x) ** 2 / sxx)
        mid = base + slope * x
        points.append({"step": step, "value": round(mid, 3), "low": round(mid - half, 3),
                       "high": round(mid + half, 3)})
    return {"available": True, "method": "linear trend, 95% prediction interval", "points": points,
            "slope_per_step": round(slope, 4), "observations": n,
            "assumption": "The recent trend continues; seasonality is not modelled."}


SERIES = {
    "signups_weekly": ("product_events", """SELECT count(DISTINCT user_email) AS n FROM product_events
        WHERE event = 'signed_up' AND occurred_at >= w.at AND occurred_at < w.at + interval '7 days'"""),
    "payments_weekly": ("payments", """SELECT count(*) AS n FROM payments
        WHERE paid_at >= w.at AND paid_at < w.at + interval '7 days'"""),
    "search_clicks_weekly": ("blog_search_days", """SELECT COALESCE(sum(clicks), 0) AS n
        FROM blog_search_days WHERE day >= w.at::date AND day < (w.at + interval '7 days')::date"""),
}


def _forecast(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    source, sql = SERIES[args["series"]]
    column = {"product_events": "occurred_at", "payments": "paid_at",
              "blog_search_days": "day"}[source]
    first = one(f"SELECT min({column})::timestamptz AS at FROM {source}")["at"]
    rows = [] if first is None else q(
        f"""SELECT (SELECT n FROM ({sql}) AS s) AS n
            FROM generate_series(GREATEST(date_trunc('week', %s::timestamptz),
                                          date_trunc('week', now()) - interval '26 weeks'),
                                 date_trunc('week', now()) - interval '7 days',
                                 interval '7 days') AS w(at) ORDER BY w.at""", (first,))
    values = [float(r["n"]) for r in rows]
    return {"series": args["series"], "source": source, "history": values,
            "forecast": forecast(values, args.get("weeks", 4))}


_days = i("Window in days", low=1, high=365)
_limit = i(low=1, high=100)
for tool in (
    Tool("metrics.company", "Company figures, each with source, window, denominator, freshness and "
                            "any gap. Report a null value as not available, never as zero.",
         obj((), days=_days), {"metrics": "array", "read_at": "string"}, _company, "data",
         data_class="financial"),
    Tool("metrics.activation", "How far recent sign-ups got: backtest, paper strategy, subscription.",
         obj((), days=_days),
         {"cohort": "string", "stages": "object", "source": "string", "fresh_as_of": "string",
          "gap": "string"}, _activation, "data"),
    Tool("metrics.stalled_signups", "Accounts that signed up and never ran anything, by pseudonym.",
         obj((), days=_days, limit=_limit),
         {"customers": "array", "source": "string", "definition": "string"}, _stalled,
         "customer_success", data_class="confidential"),
    Tool("metrics.churn_signals", "Subscribers with a stated churn signal, by pseudonym.",
         obj((), limit=_limit), {"customers": "array", "source": "string", "method": "string"},
         _churn, "customer_success", data_class="confidential"),
    Tool("metrics.customer_timeline", "One customer's product events, by pseudonym.",
         obj(("customer",), customer=s("cust_ reference", max=40, pattern=r"cust_[0-9a-f]{12}")),
         {"events": "array", "source": "string"}, _timeline, "customer_success",
         data_class="customer_sensitive", customer_sensitive=True),
    Tool("metrics.content_performance", "Scored posts: percentile against the platform's own history.",
         obj((), platform=s(max=30), days=_days, limit=_limit),
         {"posts": "array", "source": "string", "gap": "string"}, _content, "marketing"),
    Tool("metrics.search_performance", "Google Search clicks, impressions and position for the blog.",
         obj((), days=_days, limit=_limit),
         {"pages": "array", "queries": "array", "source": "string", "gap": "string"}, _search,
         "marketing"),
    Tool("metrics.forecast", "A computed trend forecast with an interval. Do not do this arithmetic "
                             "yourself.",
         obj(("series",), series=s(enum=sorted(SERIES)), weeks=i(low=1, high=12)),
         {"series": "string", "source": "string", "history": "array", "forecast": "object"},
         _forecast, "data"),
):
    register(tool)
