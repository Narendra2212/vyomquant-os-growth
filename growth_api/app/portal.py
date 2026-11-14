"""Creator_Portal: what a creator can see of their own programme (R14, R15.1, R15.5).

**This module does not import `db`, and that is the mechanism rather than a style choice.**
It holds no `q`, no `one`, no connection -- so there is no handle here with which to issue an
unscoped query, and "the portal reads nothing outside Scoped_Accessor" becomes a fact about
the import graph that a test asserts (R15.6). It deliberately does not import `affiliates`,
`auth` or `ui` either: each of those reaches `db`, and importing one would put a query handle
one attribute lookup away and make the claim untrue again.

The cost is a duplicated stylesheet, which is presentation and cannot leak a row.

Every claim about the product is interpolated from `data/product_facts.json` (R14.6), so the
page holds no profit, return or win-rate figure and cannot drift from the compliance copy.
A token that does not resolve -- unknown, revoked, or an affiliate whose status ended access
-- yields 404 and renders nothing (R15.5, R16.2). 404 rather than 403, so a probe cannot tell
a wrong token from a revoked one.
"""
import html
import json
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from .money import Money, display
from .scope import ScopedAccessor

router = APIRouter()

PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")
HOLD_DAYS = int(os.getenv("AFF_HOLD_DAYS", "30").strip() or 30)
#: Settlement_Currency (R6.7). Read from the environment rather than through
#: `affiliates.settlement_currency`, because importing that module would pull `db` into
#: this one's import graph. It is deliberately not a column on `affiliate_stats_minor`:
#: migration `010` left it off because the currency is configuration, and a view reporting
#: max(amount_currency) would be guessing which setting produced the rows.
SETTLEMENT = os.getenv("PAYOUT_SETTLEMENT_CURRENCY", "INR").strip().upper() or "INR"
FACTS = json.loads((Path(__file__).parent / "data" / "product_facts.json").read_text(
    encoding="utf-8"))

#: Duplicated from `affiliates.CSS` on purpose: importing it would pull `db` into this
#: module's import graph through `affiliates`, which is the one thing R15.6 forbids here.
CSS = ('<meta name=viewport content="width=device-width,initial-scale=1"><style>'
       "body{font:15px/1.55 system-ui;max-width:860px;margin:24px auto;padding:0 14px;"
       "background:#0b0f17;color:#e6e9ef}a{color:#7fb4ff}"
       ".card{background:#151b26;border:1px solid #263042;border-radius:10px;padding:14px;"
       "margin:14px 0}.muted{color:#8a94a6;font-size:13px}"
       "table{width:100%;border-collapse:collapse}td,th{padding:6px;"
       "border-bottom:1px solid #263042;text-align:left}.big{font-size:26px;font-weight:600}"
       ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}"
       "code{background:#0b0f17;padding:2px 6px;border-radius:4px}</style>")


def _e(value) -> str:
    """HTML-escape. Every interpolated value passes through here or through `_money`."""
    return html.escape("" if value is None else str(value))


def _money(minor, currency) -> str:
    """A Money_Amount as display text (R6.8), or an em dash when the row carries none."""
    if minor is None or not currency:
        return "&mdash;"
    return _e(display(Money(int(minor), currency)))


def _table(head: str, rows: list[str], empty: str) -> str:
    """One table, or an explicit empty note. A creator with no rows yet sees why, not a
    blank panel that reads as a broken page."""
    cols = head.count("<th>") or 1
    body = "".join(rows) or ('<tr><td colspan=' + str(cols) + ' class=muted>'
                              + empty + "</td></tr>")
    return "<table><tr>" + head + "</tr>" + body + "</table>"


@router.get("/p/{token}", response_class=HTMLResponse)
def dashboard(token: str):
    """The creator dashboard. Same path the welcome email has always linked to."""
    acc = ScopedAccessor.for_token(token)
    if acc is None:
        raise HTTPException(404)
    s = acc.summary()
    sc = acc.scope
    link = PUBLIC_URL + "/r/" + (sc.code or "")

    accounts = _table(
        "<th>Referred account</th><th>Joined</th><th>Plan</th><th>Earned</th>",
        ["<tr><td>" + _e(r["user_email"]) + "</td><td>" + _e(r["signup_at"])
         + "</td><td>" + _e(r["current_plan"]) + "</td><td>"
         + _money(r["total_minor"], r["currency"]) + "</td></tr>"
         for r in acc.referred_accounts()],
        "No referred accounts yet")

    def _fx(r) -> str:
        """The source amount and rate, shown only where an Fx_Rate_Record was applied
        (R14.4). A row whose currencies matched has NULL FX columns and shows nothing."""
        if r["fx_rate"] is None:
            return "&mdash;"
        return (_money(r["src_amount_minor"], r["src_currency"]) + " @ "
                + _e(r["fx_rate"]) + " <span class=muted>" + _e(r["fx_source"])
                + "</span>")

    commissions = _table(
        "<th>Date</th><th>Base</th><th>Rate</th><th>Earned</th><th>Source (FX)</th>"
        "<th>Status</th>",
        ["<tr><td>" + _e(r["created_at"]) + "</td><td>"
         + _money(r["base_minor"], r["amount_currency"]) + "</td><td>"
         + _e(r["rate_pct"]) + "%</td><td>"
         + _money(r["amount_minor"], r["amount_currency"]) + "</td><td>" + _fx(r)
         + "</td><td>" + _e(r["status"]) + "</td></tr>"
         for r in acc.commissions()],
        "No commissions yet")

    pay_rows = []
    for p in acc.payouts():
        settled = acc.payout_commissions(p["id"])
        pay_rows.append(
            "<tr><td>" + _e(p["period"]) + "</td><td>"
            + _money(p["gross_minor"], p["currency"]) + "</td><td>"
            + _money(p["tds_minor"], p["currency"]) + "</td><td>"
            + _money(p["net_minor"], p["currency"]) + "</td><td>"
            + _e(p["status"]) + "</td><td>" + str(len(settled)) + "</td></tr>")
    payouts = _table("<th>Month</th><th>Gross</th><th>TDS</th><th>Net</th><th>Status</th>"
                     "<th>Commissions settled</th>", pay_rows, "No payouts yet")

    clicks = _table("<th>Content tag</th><th>Clicks</th>",
                    ["<tr><td>" + _e(r["tag"]) + "</td><td>" + _e(r["clicks"])
                     + "</td></tr>" for r in acc.clicks_by_content()],
                    "No clicks yet")
    # R14.6: every claim comes from product_facts.json, so the page cannot drift from the
    # compliance copy and holds no performance figure of any kind.
    rules = "".join("<li>Never claim: " + _e(c) + "</li>" for c in FACTS["do_not_claim"])
    rules += "<li>" + _e(FACTS["india_note"]) + "</li>"

    note = "" if sc.status == "active" else (
        "<p class=card>Your link is not active yet. <a href='/contract/" + _e(token)
        + "'>Accept the agreement</a> to activate it.</p>")
    first = (sc.name or "there").split()[0]
    cur = SETTLEMENT
    def kpi(label, value):
        return ("<div class=card><div class=muted>" + label + "</div><div class=big>"
                + value + "</div></div>")

    cards = (kpi("Clicks", _e(s.get("clicks", 0)))
             + kpi("Signups", _e(s.get("signups", 0)))
             + kpi("Paid users", _e(s.get("paid_users", 0)))
             + kpi("Pending (hold " + str(HOLD_DAYS) + "d)",
                   _money(s.get("pending_minor"), cur))
             + kpi("Ready for payout", _money(s.get("payable_minor"), cur))
             + kpi("Paid to you", _money(s.get("paid_out_minor"), cur)))

    return ("<!doctype html>" + CSS + "<title>Creator dashboard</title>"
            + "<h2>Hi " + _e(first) + "</h2>" + note
            + "<div class=card><div class=muted>Your link</div><div><code>" + _e(link)
            + "</code></div><div class=muted>Track each video or post separately: <code>"
            + _e(link) + "?c=video-name</code></div></div>"
            + "<div class=grid>" + cards + "</div>"
            + "<div class=card><b>Referred accounts</b>" + accounts + "</div>"
            + "<div class=card><b>Commissions</b>" + commissions + "</div>"
            + "<div class=card><b>Payouts</b>" + payouts + "</div>"
            + "<div class=card><b>Clicks by content</b>" + clicks + "</div>"
            + "<div class=card><b>" + _e(FACTS["name"]) + " content rules</b><ul>" + rules
            + "</ul><a href='/contract/" + _e(token) + "'>View your agreement</a></div>")

