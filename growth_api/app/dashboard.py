"""Dashboard home: the numbers that matter, on one screen."""
import os

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, RedirectResponse

from .common import require_viewer
from .db import one, q
from .ui import admin_page, bar_chart, esc, funnel, inr, progress

router = APIRouter(dependencies=[Depends(require_viewer)])
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")


def _defer_alert_hours() -> int:
    """Age at which an FX-deferred commission is worth alerting on (R5.5, task 18.3).

    Read per call rather than at import so a restart is not needed to change it, and floored at
    one hour: zero would count every deferral ever created, including the one written a second
    ago that the hourly sweep is about to clear, and a card that always shows a number nobody
    needs to act on is a card people learn to ignore.
    """
    try:
        return max(1, int(os.getenv("FX_DEFER_ALERT_HOURS", "24").strip() or 24))
    except ValueError:
        return 24


def can(role: str) -> bool:
    from .auth import ROLE_RANK, current_user
    u = current_user()
    return bool(u) and ROLE_RANK[u["role"]] >= ROLE_RANK[role]


def pending_count() -> int:
    return one("SELECT count(*) n FROM drafts WHERE status='pending'")["n"]


def _delta(now: int, before: int) -> str:
    if not before:
        return "new" if now else ""
    d = 100 * (now - before) / before
    color = "ok" if d >= 0 else "bad"
    return f'<span class="pill {color}">{"▲" if d >= 0 else "▼"} {abs(d):.0f}% vs prev 7d</span>'


@router.get("/admin/", include_in_schema=False)
def _slash():
    return RedirectResponse("/admin")


@router.get("/admin", response_class=HTMLResponse)
def dashboard():
    k = one("""SELECT
      (SELECT count(DISTINCT user_email) FROM product_events WHERE event='signed_up' AND occurred_at > now()-interval '7 days') signups_7d,
      (SELECT count(DISTINCT user_email) FROM product_events WHERE event='signed_up'
         AND occurred_at BETWEEN now()-interval '14 days' AND now()-interval '7 days') signups_prev_7d,
      (SELECT count(DISTINCT user_email) FROM payments WHERE refunded_at IS NULL AND paid_at > now()-interval '30 days') paid_30d,
      (SELECT coalesce(sum(amount_inr),0) FROM payments WHERE refunded_at IS NULL AND paid_at > now()-interval '30 days') revenue_30d,
      (SELECT coalesce(sum(p.amount_inr),0) FROM payments p JOIN attributions t ON t.user_email=p.user_email
         WHERE t.kind='affiliate' AND t.status='valid' AND p.refunded_at IS NULL AND p.paid_at > now()-interval '30 days') creator_revenue_30d,
      (SELECT count(*) FROM affiliates WHERE status='active') active_creators,
      (SELECT count(*) FROM affiliates WHERE status='applied') creator_applications,
      (SELECT count(*) FROM drafts WHERE status='pending') pending,
      (SELECT count(*) FROM drafts WHERE status='sent' AND sent_at > now()-interval '7 days') sent_7d,
      (SELECT count(*) FROM attributions WHERE kind='referral' AND attributed_at > now()-interval '30 days') referral_signups_30d,
      (SELECT coalesce(sum(amount_inr),0) FROM commissions WHERE status IN ('pending','payable','adjustment') AND payout_id IS NULL) commissions_owed,
      -- R5.5 (task 18.3). Read from `reconciliation_open` rather than counting the base table,
      -- because the view is what defines "unresolved" and a second copy of that predicate here
      -- would be a second thing to keep true.
      (SELECT count(*) FROM reconciliation_open) open_divergences,
      -- Deferrals older than FX_DEFER_ALERT_HOURS. Age, not attempt count: a deferral the sweep
      -- has retried many times in an hour is working as designed, while one sitting untouched
      -- for a day means the thing it waits for is not coming.
      (SELECT count(*) FROM deferred_commissions WHERE resolved_at IS NULL
         AND created_at < now() - make_interval(hours => %s)) stale_deferrals""",
            (_defer_alert_hours(),))

    days = q(f"""SELECT to_char(d, 'DD Mon') label,
                   (SELECT count(DISTINCT user_email) FROM product_events
                     WHERE event='signed_up' AND (occurred_at AT TIME ZONE '{TZ}')::date = d::date) n
                 FROM generate_series((now() AT TIME ZONE '{TZ}')::date - 29, (now() AT TIME ZONE '{TZ}')::date, interval '1 day') d""")
    rev = q(f"""SELECT to_char(d, 'DD Mon') label,
                  (SELECT coalesce(sum(amount_inr),0) FROM payments
                    WHERE refunded_at IS NULL AND (paid_at AT TIME ZONE '{TZ}')::date = d::date) n
                FROM generate_series((now() AT TIME ZONE '{TZ}')::date - 29, (now() AT TIME ZONE '{TZ}')::date, interval '1 day') d""")
    f = one("SELECT * FROM funnel_last_30d") or {}
    top = q("""SELECT name, code, clicks, signups, paid_users FROM affiliate_stats WHERE status='active'
               ORDER BY paid_users DESC, signups DESC, clicks DESC LIMIT 8""")
    pipe = {r["stage"]: r["n"] for r in q("SELECT stage, count(*) n FROM contacts WHERE kind='creator' GROUP BY stage")}
    launch = one("""SELECT count(*) total, count(*) FILTER (WHERE status IN ('submitted','live','skipped')) done,
                    count(*) FILTER (WHERE status='live') live FROM launch_platforms""")
    nxt = q("SELECT name, url, category FROM launch_platforms WHERE status IN ('todo','ready') ORDER BY wave, priority LIMIT 4")
    upcoming = q(f"""SELECT id, channel, coalesce(subject, left(body, 60)) title,
                       to_char(scheduled_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') at
                     FROM drafts WHERE status='approved' AND scheduled_at > now() ORDER BY scheduled_at LIMIT 6""")
    content_wk = {r["status"]: r["n"] for r in q("""SELECT status, count(*) n FROM drafts WHERE kind='content'
                                                    AND created_at > now()-interval '7 days' GROUP BY status""")}

    kpis = [
        ("Signups (7d)", f"{k['signups_7d']:,}", _delta(k["signups_7d"], k["signups_prev_7d"])),
        ("Paying users (30d)", f"{k['paid_30d']:,}", ""),
        ("Revenue (30d, ex-GST)", inr(k["revenue_30d"]), ""),
        ("From creators (30d)", inr(k["creator_revenue_30d"]),
         f'<span class=muted>{100 * float(k["creator_revenue_30d"]) / float(k["revenue_30d"]):.0f}% of revenue</span>' if float(k["revenue_30d"]) else ""),
        ("Active creators", f"{k['active_creators']}",
         f'<a href="/admin/affiliates">{k["creator_applications"]} new applications</a>' if k["creator_applications"] else ""),
        ("Waiting for you", f"{k['pending']}", ('<a href="/admin/pipeline/review">Open the review inbox →</a>' if can("editor") else "")
         if k["pending"] else '<span class=muted>Inbox zero</span>'),
        ("Sent / posted (7d)", f"{k['sent_7d']}", ""),
        ("Commissions owed", inr(k["commissions_owed"]),
         '<a href="/admin/payouts">Payouts →</a>' if can("admin") else ""),
        # R5.5, task 18.3: beside "Commissions owed" on purpose. An unresolved divergence means
        # the two systems disagree about money, so it belongs next to the money figure rather
        # than on a page an admin visits only when already suspicious.
        ("Open divergences", f"{k['open_divergences']}",
         ('<a href="/admin/reconciliation">Reconciliation →</a>' if can("admin") else "")
         if k["open_divergences"] else '<span class=muted>Systems agree</span>'),
        ("Deferred over " + str(_defer_alert_hours()) + "h", f"{k['stale_deferrals']}",
         ('<a href="/admin/reconciliation">Review →</a>' if can("admin") else "")
         if k["stale_deferrals"] else '<span class=muted>Nothing waiting</span>'),
    ]
    kpi_html = "".join(f'<div class="card kpi"><div class=l>{l}</div><div class=v>{v}</div><div class=s>{s}</div></div>' for l, v, s in kpis)

    steps = [("Signed up", f.get("signups") or 0), ("Ran a backtest", f.get("backtested") or 0),
             ("Paper trading", f.get("paper") or 0), ("Paid", f.get("paid") or 0), ("Live trading", f.get("live") or 0)]
    top_rows = "".join(f"<tr><td>{esc(t['name'])}<div class=muted>{esc(t['code'])}</div></td><td>{t['clicks']}</td>"
                       f"<td>{t['signups']}</td><td><b>{t['paid_users']}</b></td></tr>" for t in top) \
        or '<tr><td colspan=4 class=muted>No active creators yet. <a href="/join">Share the /join page</a>.</td></tr>'
    stages = [("new", "Found"), ("researched", "Qualified"), ("drafted", "Drafted"), ("contacted", "Contacted"),
              ("replied", "Replied"), ("interested", "Interested"), ("onboarded", "Joined")]
    pipe_html = "".join(f'<div class="card kpi" style="margin:0"><div class=l>{lbl}</div><div class=v>{pipe.get(s, 0)}</div></div>'
                        for s, lbl in stages)
    nxt_html = "".join(f'<li><a href="{esc(n["url"])}" target=_blank>{esc(n["name"])}</a> <span class=muted>{esc(n["category"])}</span></li>' for n in nxt)
    up_html = "".join(f'<tr><td>{esc(u["at"])}</td><td><span class=pill>{esc(u["channel"])}</span></td><td>{esc(u["title"])}</td></tr>' for u in upcoming) \
        or f'<tr><td class=muted colspan=3>Nothing scheduled.{" <a href=/admin/studio>Create content →</a>" if can("editor") else ""}</td></tr>'

    body = f"""<div class=row style="justify-content:space-between"><h1>Dashboard</h1>
{'<a class=btn href="/admin/pipeline/create">+ Create content</a>' if can("editor") else ''}</div>
<div class=grid>{kpi_html}</div>
<div class=two>
 <div class=card><b>Signups per day</b> <span class=muted>last 30 days</span>{bar_chart([d['label'] for d in days], [d['n'] for d in days])}</div>
 <div class=card><b>Revenue per day</b> <span class=muted>last 30 days, ₹ ex-GST</span>{bar_chart([d['label'] for d in rev], [float(d['n']) for d in rev])}</div>
</div>
<div class=two>
 <div class=card><b>Product funnel</b> <span class=muted>last 30 days</span>{funnel(steps)}</div>
 <div class=card><b>Top creators</b><table><tr><th>Creator</th><th>Clicks</th><th>Signups</th><th>Paid</th></tr>{top_rows}</table>
 <div class=muted style="margin-top:8px">{k['referral_signups_30d']} signups from user referrals in the last 30 days</div></div>
</div>
<h2>Creator outreach pipeline</h2><div class=grid>{pipe_html}</div>
<div class=two>
 <div class=card><b>Scheduled posts</b><table>{up_html}</table>
 <div class=muted style="margin-top:8px">This week's content: {content_wk.get('pending', 0)} waiting · {content_wk.get('approved', 0)} approved ·
 {content_wk.get('sent', 0)} posted · {content_wk.get('rejected', 0)} rejected</div></div>
 <div class=card><b>Launch progress</b> <span class=muted>{launch['live']} listings live</span>{progress(launch['done'], launch['total'])}
 <div class=muted style="margin-top:10px">Next up:</div><ul style="margin:6px 0 0 18px;padding:0">{nxt_html or '<li class=muted>All done 🎉</li>'}</ul>
 {'<a href="/admin/launch">Open launch tracker →</a>' if can("editor") else ''}</div>
</div>"""
    return admin_page("Dashboard", body, "dashboard", k["pending"])
