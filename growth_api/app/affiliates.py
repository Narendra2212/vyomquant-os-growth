"""Creator affiliate program.

Zero upfront. Creators earn 20-40% of the net revenue from every paid user who signs up through
their link, recurring for AFF_RECURRING_MONTHS. Tiered by how many active paid users they bring,
or a fixed rate written into their contract.
"""
import hashlib
import html
import os
import re
import secrets
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import llm
from .auth import audit, current_user
from .common import APP_URL, require_admin, require_key, require_viewer, save_draft
from .db import one, q
from .ui import admin_page

router = APIRouter()

PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")
TIERS = sorted((int(a), Decimal(b)) for a, b in
               (t.split(":") for t in os.getenv("AFF_TIERS", "0:20,10:30,25:40").split(",")))
RECURRING_MONTHS = int(os.getenv("AFF_RECURRING_MONTHS", "12"))
COOKIE_DAYS = int(os.getenv("AFF_COOKIE_DAYS", "60"))
HOLD_DAYS = int(os.getenv("AFF_HOLD_DAYS", "30"))
MIN_PAYOUT = Decimal(os.getenv("AFF_MIN_PAYOUT_INR", "1000"))
TDS_RATE = Decimal(os.getenv("TDS_RATE", "0.02"))            # confirm with your CA
TDS_THRESHOLD = Decimal(os.getenv("TDS_THRESHOLD_INR", "20000"))  # per affiliate per financial year
CONTRACT_VERSION = "v1"
DISPOSABLE = {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "yopmail.com",
              "trashmail.com", "getnada.com", "sharklasers.com", "temp-mail.org"}

CSS = """<meta name=viewport content="width=device-width,initial-scale=1"><style>
body{font:15px/1.55 system-ui;max-width:780px;margin:24px auto;padding:0 14px;background:#0b0f17;color:#e6e9ef}
a{color:#7fb4ff}.card{background:#151b26;border:1px solid #263042;border-radius:10px;padding:14px;margin:14px 0}
input,select,textarea{width:100%;box-sizing:border-box;background:#0b0f17;color:#e6e9ef;border:1px solid #263042;
border-radius:6px;padding:8px;margin:4px 0 10px;font:inherit}button{padding:9px 16px;border:0;border-radius:6px;
background:#2f7d5b;color:#fff;cursor:pointer;margin-right:6px}.muted{color:#8a94a6;font-size:13px}
table{width:100%;border-collapse:collapse}td,th{padding:6px;border-bottom:1px solid #263042;text-align:left}
.big{font-size:26px;font-weight:600}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
code{background:#0b0f17;padding:2px 6px;border-radius:4px}</style>"""


def _h(x):
    return hashlib.sha256((x or "").encode()).hexdigest()[:24]


def money(x) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def tier_rate(active_paid: int) -> Decimal:
    rate = TIERS[0][1]
    for threshold, r in TIERS:
        if active_paid >= threshold:
            rate = r
    return rate


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20] or "creator"
    return f"{s}-{secrets.token_hex(2)}"


# ---------------- tracking link ----------------

@router.get("/r/{code}")
def track(code: str, request: Request, c: str | None = None):
    code = code.lower()
    aff = one("SELECT id FROM affiliates WHERE code=%s AND status='active'", (code,))
    ref = None if aff else one("SELECT user_email FROM referral_codes WHERE code=%s", (code,))
    if not aff and not ref:
        return RedirectResponse(APP_URL, status_code=302)
    click_id = secrets.token_urlsafe(12)
    q("INSERT INTO clicks (id, kind, code, utm_content, ip_hash, ua_hash) VALUES (%s,%s,%s,%s,%s,%s)",
      (click_id, "affiliate" if aff else "referral", code, c,
       _h(request.client.host if request.client else ""), _h(request.headers.get("user-agent"))))
    medium = "creator" if aff else "referral"
    return RedirectResponse(f"{APP_URL}/?ref={code}&vq_click={click_id}&utm_source={medium}"
                            f"&utm_medium={medium}&utm_campaign={code}" + (f"&utm_content={c}" if c else ""),
                            status_code=302)


# ---------------- attribution + money (called from /events) ----------------

def attribute_signup(email: str, props: dict):
    """First touch that arrives with a valid code wins; never overwritten later."""
    code, click_id = (props.get("ref_code") or "").lower(), props.get("click_id")
    if not code or one("SELECT 1 FROM attributions WHERE user_email=%s", (email,)):
        return None
    click = one("SELECT * FROM clicks WHERE id=%s", (click_id,)) if click_id else None
    if click and (click["code"] != code or
                  (datetime.now(timezone.utc) - click["created_at"]).days > COOKIE_DAYS):
        click = None
    aff = one("SELECT id, email FROM affiliates WHERE code=%s AND status='active'", (code,))
    ref = None if aff else one("SELECT user_email FROM referral_codes WHERE code=%s", (code,))
    if not aff and not ref:
        return None
    owner = (aff or {}).get("email") or (ref or {}).get("user_email")
    status, reason = "valid", None
    if owner and owner.lower() == email:
        status, reason = "rejected", "self-referral"
    elif email.split("@")[-1] in DISPOSABLE:
        status, reason = "flagged", "disposable email domain"
    elif not click:
        status, reason = "flagged", "no matching click within window (code typed manually?)"
    q("""INSERT INTO attributions (user_email, kind, affiliate_id, referrer_email, code, click_id, utm_content, status, flag_reason)
         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
      (email, "affiliate" if aff else "referral", aff["id"] if aff else None,
       ref["user_email"] if ref else None, code, click_id, click["utm_content"] if click else None, status, reason))
    return status


def on_payment(email: str, payment_id: str, amount_inr, plan: str | None = None):
    inserted = one("""INSERT INTO payments (payment_id, user_email, amount_inr, plan) VALUES (%s,%s,%s,%s)
                      ON CONFLICT DO NOTHING RETURNING payment_id""", (payment_id, email, amount_inr, plan))
    if not inserted:
        return None  # duplicate webhook
    att = one("SELECT * FROM attributions WHERE user_email=%s AND status='valid'", (email,))
    if not att:
        return None
    if att["kind"] == "referral":
        from .referrals import on_referee_payment
        return on_referee_payment(att["referrer_email"], email, payment_id)
    aff = one("SELECT * FROM affiliates WHERE id=%s", (att["affiliate_id"],))
    if aff["status"] not in ("active", "paused"):
        return None
    first = one("SELECT min(paid_at) f FROM payments WHERE user_email=%s AND refunded_at IS NULL", (email,))["f"]
    if (datetime.now(timezone.utc) - first).days > RECURRING_MONTHS * 30.5:
        return None
    if aff["rate_override"] is not None:
        rate = Decimal(aff["rate_override"])
    else:
        active = one("SELECT active_paid_users n FROM affiliate_stats WHERE id=%s", (aff["id"],))["n"]
        rate = tier_rate(active)
    amount = money(Decimal(amount_inr) * rate / 100)
    q("""INSERT INTO commissions (affiliate_id, payment_id, user_email, base_inr, rate_pct, amount_inr)
         VALUES (%s,%s,%s,%s,%s,%s)""", (aff["id"], payment_id, email, amount_inr, rate, amount))
    return {"affiliate_id": aff["id"], "rate": float(rate), "amount": float(amount)}


def on_refund(payment_id: str):
    q("UPDATE payments SET refunded_at=now() WHERE payment_id=%s AND refunded_at IS NULL", (payment_id,))
    q("UPDATE commissions SET status='clawed_back' WHERE payment_id=%s AND status IN ('pending','payable') AND payout_id IS NULL",
      (payment_id,))
    paid = one("SELECT * FROM commissions WHERE payment_id=%s AND status='paid'", (payment_id,))
    if paid:  # already paid out: deduct from next payout
        q("""INSERT INTO commissions (affiliate_id, payment_id, user_email, base_inr, rate_pct, amount_inr, status)
             VALUES (%s,%s,%s,%s,%s,%s,'adjustment') ON CONFLICT DO NOTHING""",
          (paid["affiliate_id"], payment_id, paid["user_email"], paid["base_inr"], paid["rate_pct"], -paid["amount_inr"]))
    q("UPDATE referral_rewards SET status='void' WHERE payment_id=%s AND status IN ('pending','ready')", (payment_id,))


# ---------------- application form (public) ----------------

@router.get("/join", response_class=HTMLResponse)
def join_form():
    tiers = " · ".join(f"{int(r)}% from {n} active paid users" for n, r in TIERS)
    return f"""<!doctype html>{CSS}<title>VyomQuant Creator Program</title>
<h1>VyomQuant Creator Program</h1>
<p>Make honest content about algorithmic trading. Earn <b>20–40% of the revenue</b> from every paid user
who joins through your link, <b>every month for {RECURRING_MONTHS} months</b>. Zero upfront, no minimum
audience. Built for small and growing creators.</p>
<p class=muted>{tiers}. Paid monthly via UPI/bank once you cross ₹{MIN_PAYOUT:,.0f}.</p>
<form method=post class=card>
<label>Name</label><input name=name required>
<label>Email</label><input name=email type=email required>
<label>Main platform</label><select name=platform>
<option>youtube</option><option>instagram</option><option>x</option><option>telegram</option>
<option>linkedin</option><option>tradingview</option><option>blog</option><option>discord</option><option>other</option></select>
<label>Channel / profile link</label><input name=channel_url required>
<label>Approx. followers</label><input name=audience_size type=number min=0>
<label>What do you teach? (one or two lines)</label><textarea name=about rows=3></textarea>
<label><input type=checkbox name=agree required style="width:auto"> I won't promise returns or profits, and I'll
disclose that I earn from my link.</label><br><br>
<button>Apply</button></form>"""


@router.post("/join", response_class=HTMLResponse)
def join_submit(name: str = Form(...), email: str = Form(...), platform: str = Form("other"),
                channel_url: str = Form(...), audience_size: int | None = Form(None), about: str = Form("")):
    email = email.strip().lower()
    q("""INSERT INTO affiliates (name, email, platform, channel_url, audience_size, notes)
         VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (email) DO NOTHING""",
      (name.strip(), email, platform, channel_url.strip(), audience_size, about[:1000]))
    return f"{CSS}<h2>Thanks, {html.escape(name)}!</h2><p>We review applications within 2 working days and will email you.</p>"


def invite_affiliate(aff_id: int, rate_override=None):
    """Approve: create code + private token, queue welcome email with contract link."""
    aff = one("SELECT * FROM affiliates WHERE id=%s", (aff_id,))
    code = aff["code"] or slugify(aff["name"])
    token = aff["token"] or secrets.token_urlsafe(24)
    q("""UPDATE affiliates SET code=%s, token=%s, rate_override=%s, status='invited' WHERE id=%s""",
      (code, token, rate_override, aff_id))
    contact = one("SELECT id FROM contacts WHERE lower(email)=%s OR (channel_url IS NOT NULL AND channel_url=%s)",
                  (aff["email"], aff["channel_url"]))
    if contact:
        q("UPDATE contacts SET stage='interested', email=coalesce(email,%s), updated_at=now() WHERE id=%s",
          (aff["email"], contact["id"]))
    else:
        contact = one("""INSERT INTO contacts (kind, name, email, channel_url, platform, audience_size, stage, source)
                         VALUES ('creator',%s,%s,%s,%s,%s,'interested','affiliate') RETURNING id""",
                      (aff["name"], aff["email"], aff["channel_url"], aff["platform"], aff["audience_size"]))
    # stop any cold sequence still queued for this person
    q("UPDATE drafts SET status='rejected', reviewer_note='joined program' WHERE contact_id=%s AND kind IN ('outreach','followup') AND status IN ('pending','approved')",
      (contact["id"],))
    q("UPDATE affiliates SET contact_id=%s WHERE id=%s", (contact["id"], aff_id))
    rate_txt = f"a fixed {rate_override}%" if rate_override else \
        " / ".join(f"{int(r)}%" for _, r in TIERS) + " (rises as you bring more paid users)"
    body = (f"Hi {aff['name'].split()[0]},\n\nWelcome to the VyomQuant Creator Program. Your revenue share is {rate_txt}, "
            f"recurring for {RECURRING_MONTHS} months on every paid user from your link.\n\n"
            f"1) Review and accept the agreement: {PUBLIC_URL}/contract/{token}\n"
            f"2) Your dashboard (link, stats, earnings): {PUBLIC_URL}/p/{token}\n"
            f"3) Your link activates once you accept: {PUBLIC_URL}/r/{code}\n\n"
            "Reply to this email with any questions.\n\nNarendra\nFounder, VyomQuant")
    save_draft("affiliate", "email", "Welcome to the VyomQuant Creator Program", body, contact_id=contact["id"])
    return {"code": code, "token": token}


# ---------------- contract (clickwrap) ----------------

def _md(md: str) -> str:
    out, in_list = [], False
    for line in md.splitlines():
        line = html.escape(line)
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{line[2:]}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.startswith("## "):
            out.append(f"<h3>{line[3:]}</h3>")
        elif line.startswith("# "):
            out.append(f"<h2>{line[2:]}</h2>")
        elif line.strip():
            out.append(f"<p>{line}</p>")
    return "\n".join(out + (["</ul>"] if in_list else []))


def render_contract(aff) -> str:
    tpl = (Path(__file__).parent / "templates" / f"creator_agreement_{CONTRACT_VERSION}.md").read_text()
    rate = (f"a fixed **{aff['rate_override']}%**" if aff["rate_override"] is not None else
            "tiered: " + ", ".join(f"**{int(r)}%** when the Creator has {n}+ active paid referred users" for n, r in TIERS))
    vals = {"creator_name": aff["name"], "creator_email": aff["email"], "channel_url": aff["channel_url"] or "",
            "code": aff["code"], "rate": rate, "months": RECURRING_MONTHS, "cookie_days": COOKIE_DAYS,
            "hold_days": HOLD_DAYS, "min_payout": f"{MIN_PAYOUT:,.0f}", "date": date.today().isoformat(),
            "company": os.getenv("COMPANY_LEGAL_NAME", "VyomQuant Technologies"),
            "jurisdiction": os.getenv("COMPANY_JURISDICTION_CITY", "[City]"), "version": CONTRACT_VERSION}
    for k, v in vals.items():
        tpl = tpl.replace("{{" + k + "}}", str(v))
    return tpl


@router.get("/contract/{token}", response_class=HTMLResponse)
def contract_page(token: str):
    aff = one("SELECT * FROM affiliates WHERE token=%s", (token,))
    if not aff:
        raise HTTPException(404)
    body = _md(render_contract(aff))
    if aff["contract_accepted_at"]:
        footer = f"<p class=card>Accepted by <b>{html.escape(aff['contract_accepted_name'])}</b> on {aff['contract_accepted_at']:%d %b %Y %H:%M UTC}.</p>"
    else:
        footer = """<form method=post class=card><label>Type your full legal name to accept</label>
        <input name=full_name required><label><input type=checkbox name=ok required style="width:auto">
        I have read and agree to this Agreement.</label><br><br><button>Accept agreement</button></form>"""
    return f"<!doctype html>{CSS}<title>Creator Agreement</title>{body}{footer}"


@router.post("/contract/{token}", response_class=HTMLResponse)
def contract_accept(token: str, request: Request, full_name: str = Form(...)):
    aff = one("SELECT * FROM affiliates WHERE token=%s AND status='invited'", (token,))
    if not aff:
        raise HTTPException(400, "Invitation not found or already accepted.")
    q("""UPDATE affiliates SET status='active', contract_version=%s, contract_accepted_at=now(),
         contract_accepted_name=%s, contract_accepted_ip_hash=%s WHERE id=%s""",
      (CONTRACT_VERSION, full_name.strip(), _h(request.client.host if request.client else ""), aff["id"]))
    q("UPDATE contacts SET stage='onboarded' WHERE id=%s", (aff["contact_id"],))
    return RedirectResponse(f"/p/{token}", status_code=303)


# ---------------- creator dashboard ----------------

@router.get("/p/{token}", response_class=HTMLResponse)
def dashboard(token: str):
    aff = one("SELECT * FROM affiliates WHERE token=%s", (token,))
    if not aff:
        raise HTTPException(404)
    s = one("SELECT * FROM affiliate_stats WHERE id=%s", (aff["id"],))
    rate = f"{aff['rate_override']}% fixed" if aff["rate_override"] is not None else f"{tier_rate(s['active_paid_users'])}% (tiered)"
    by_content = q("""SELECT coalesce(utm_content,'(no tag)') c, count(*) n FROM clicks WHERE code=%s
                      GROUP BY 1 ORDER BY 2 DESC LIMIT 10""", (aff["code"],))
    pays = q("SELECT period, gross_inr, tds_inr, net_inr, status, reference FROM payouts WHERE affiliate_id=%s ORDER BY period DESC", (aff["id"],))
    link = f"{PUBLIC_URL}/r/{aff['code']}"
    status_note = "" if aff["status"] == "active" else \
        f"<p class=card>Your link is not active yet. <a href='/contract/{token}'>Accept the agreement</a> to activate it.</p>"
    rows = "".join(f"<tr><td>{html.escape(r['c'])}</td><td>{r['n']}</td></tr>" for r in by_content) or "<tr><td colspan=2 class=muted>No clicks yet</td></tr>"
    prow = "".join(f"<tr><td>{p['period']}</td><td>₹{p['gross_inr']}</td><td>₹{p['tds_inr']}</td><td>₹{p['net_inr']}</td><td>{p['status']}</td></tr>" for p in pays) \
        or "<tr><td colspan=5 class=muted>No payouts yet</td></tr>"
    return f"""<!doctype html>{CSS}<title>Creator dashboard</title>
<h2>Hi {html.escape(aff['name'].split()[0])} 👋</h2>{status_note}
<div class=card><div class=muted>Your link</div><div><code>{link}</code></div>
<div class=muted>Track each video/post separately: <code>{link}?c=video-name</code></div></div>
<div class=grid>
<div class=card><div class=muted>Clicks</div><div class=big>{s['clicks']}</div></div>
<div class=card><div class=muted>Signups</div><div class=big>{s['signups']}</div></div>
<div class=card><div class=muted>Paid users</div><div class=big>{s['paid_users']}</div></div>
<div class=card><div class=muted>Your rate</div><div class=big>{rate}</div></div>
<div class=card><div class=muted>Pending (hold {HOLD_DAYS}d)</div><div class=big>₹{s['pending_inr']}</div></div>
<div class=card><div class=muted>Ready for payout</div><div class=big>₹{s['payable_inr']}</div></div>
<div class=card><div class=muted>Paid to you</div><div class=big>₹{s['paid_out_inr']}</div></div></div>
<div class=card><b>Clicks by content</b><table>{rows}</table></div>
<div class=card><b>Payouts</b><table><tr><th>Month</th><th>Gross</th><th>TDS</th><th>Net</th><th>Status</th></tr>{prow}</table></div>
<div class=card><b>Rules that keep your account active</b><ul>
<li>Always disclose: “#ad / Paid partnership with VyomQuant” (ASCI influencer guidelines).</li>
<li>Show the line “Crypto products and NFTs are unregulated and can be highly risky.”</li>
<li>Never promise profits, returns or win rates. Backtests are history, not predictions.</li>
<li>No spam, no fake reviews, no paid ads bidding on “VyomQuant”, no self-referrals.</li></ul>
<a href="/contract/{token}">View your agreement</a></div>"""


# ---------------- admin ----------------

@router.get("/admin/affiliates", response_class=HTMLResponse, dependencies=[Depends(require_viewer)])
def admin_affiliates():
    apps = q("SELECT * FROM affiliates WHERE status='applied' ORDER BY created_at")
    stats = q("SELECT * FROM affiliate_stats WHERE status IN ('invited','active','paused') ORDER BY paid_users DESC, clicks DESC")
    opts = "<option value=''>Tiered (20→30→40%)</option>" + "".join(f"<option>{r}</option>" for r in (20, 25, 30, 35, 40))
    a_html = "".join(f"""<div class=card><b>{html.escape(a['name'])}</b> · {a['platform']} · {a['audience_size'] or '?'} followers ·
      <a href="{html.escape(a['channel_url'] or '#')}" target=_blank>profile</a><div class=muted>{html.escape(a['notes'] or '')}</div>
      <form method=post action="/admin/affiliates/{a['id']}"><select name=rate>{opts}</select>
      <button name=action value=approve>Approve + send contract</button><button name=action value=decline class=bad>Decline</button></form></div>"""
                     for a in apps) or "<p class=muted>No new applications.</p>"
    s_html = "".join(f"<tr><td>{html.escape(s['name'])}</td><td>{s['code']}</td><td>{s['status']}</td><td>{s['clicks']}</td>"
                     f"<td>{s['signups']}</td><td>{s['paid_users']}</td><td>₹{s['pending_inr']}</td><td>₹{s['payable_inr']}</td></tr>" for s in stats)
    flagged = q("SELECT user_email, code, flag_reason FROM attributions WHERE status='flagged' ORDER BY attributed_at DESC LIMIT 50")
    f_html = "".join(f"""<tr><td>{html.escape(f['user_email'])}</td><td>{f['code']}</td><td>{html.escape(f['flag_reason'] or '')}</td>
      <td><form method=post action="/admin/attributions"><input type=hidden name=email value="{html.escape(f['user_email'])}">
      <button name=action value=valid>Valid</button><button name=action value=rejected class=bad>Reject</button></form></td></tr>""" for f in flagged)
    return admin_page("Creators", f"""<h1>Creators</h1><h2>Applications</h2>{a_html}
<h2>Creators</h2><div class=card><table><tr><th>Name</th><th>Code</th><th>Status</th><th>Clicks</th><th>Signups</th>
<th>Paid</th><th>Pending</th><th>Payable</th></tr>{s_html}</table></div>
<h2>Flagged attributions</h2><div class=card><table>{f_html or '<tr><td class=muted>None</td></tr>'}</table></div>
<p class=muted>Public application page: <a href="/join" target=_blank>/join</a></p>""", "creators")


@router.post("/admin/affiliates/{aff_id}", dependencies=[Depends(require_admin)])
def admin_decide(aff_id: int, action: str = Form(...), rate: str = Form("")):
    if action == "approve":
        r = Decimal(rate) if rate else None
        if r is not None and not (Decimal(20) <= r <= Decimal(40)):
            raise HTTPException(400, "rate must be 20-40")
        invite_affiliate(aff_id, r)
        audit("creator_approved", f"affiliate #{aff_id}", f"rate {r or 'tiered'}")
    else:
        q("UPDATE affiliates SET status='declined' WHERE id=%s", (aff_id,))
        audit("creator_declined", f"affiliate #{aff_id}")
    return RedirectResponse("/admin/affiliates", status_code=303)


@router.post("/admin/attributions", dependencies=[Depends(require_admin)])
def admin_attr(email: str = Form(...), action: str = Form(...)):
    q("UPDATE attributions SET status=%s WHERE user_email=%s", (action if action in ("valid", "rejected") else "flagged", email))
    audit("attribution_" + action, email)
    return RedirectResponse("/admin/affiliates", status_code=303)


# ---------------- payouts ----------------

def _fy_start(d: date) -> date:
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


@router.post("/payouts/run", dependencies=[Depends(require_key)])
def run_payouts(period: str | None = None):
    period = period or date.today().strftime("%Y-%m")
    q(f"""UPDATE commissions k SET status='payable' FROM payments p
          WHERE p.payment_id=k.payment_id AND k.status='pending' AND p.refunded_at IS NULL
            AND k.created_at < now() - interval '{HOLD_DAYS} days'""")
    created = []
    for a in q("""SELECT affiliate_id, sum(amount_inr) total FROM commissions
                 WHERE status IN ('payable','adjustment') AND payout_id IS NULL GROUP BY affiliate_id"""):
        gross = money(a["total"])
        if gross < MIN_PAYOUT or one("SELECT 1 FROM payouts WHERE affiliate_id=%s AND period=%s", (a["affiliate_id"], period)):
            continue
        fy_paid = one("SELECT coalesce(sum(gross_inr),0) s FROM payouts WHERE affiliate_id=%s AND created_at >= %s",
                      (a["affiliate_id"], _fy_start(date.today())))["s"]
        tds = money(gross * TDS_RATE) if Decimal(fy_paid) + gross > TDS_THRESHOLD else Decimal("0.00")
        p = one("""INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr) VALUES (%s,%s,%s,%s,%s)
                   RETURNING id""", (a["affiliate_id"], period, gross, tds, gross - tds))
        q("""UPDATE commissions SET payout_id=%s, status=CASE WHEN status='payable' THEN 'paid' ELSE status END
             WHERE affiliate_id=%s AND status IN ('payable','adjustment') AND payout_id IS NULL""", (p["id"], a["affiliate_id"]))
        aff = one("SELECT * FROM affiliates WHERE id=%s", (a["affiliate_id"],))
        save_draft("affiliate", "email", f"Your VyomQuant earnings for {period}: ₹{gross - tds}",
                   f"Hi {aff['name'].split()[0]},\n\nYour creator earnings for {period}:\nGross ₹{gross}\nTDS ₹{tds}\n"
                   f"Net payable ₹{gross - tds}\n\nWe'll transfer this within 7 days. Full breakdown: {PUBLIC_URL}/p/{aff['token']}\n\nNarendra",
                   contact_id=aff["contact_id"])
        created.append({"affiliate_id": a["affiliate_id"], "gross": float(gross), "tds": float(tds)})
    return {"period": period, "payouts": created}


@router.get("/admin/payouts", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def admin_payouts():
    rows = q("""SELECT o.*, a.name, a.email, a.payout_method, a.pan_provided FROM payouts o JOIN affiliates a ON a.id=o.affiliate_id
               ORDER BY o.status DESC, o.created_at DESC LIMIT 200""")
    tr = "".join(f"""<tr><td>{html.escape(r['name'])}<div class=muted>{r['payout_method'] or 'method?'} · PAN {'✓' if r['pan_provided'] else '✗'}</div></td>
      <td>{r['period']}</td><td>₹{r['gross_inr']}</td><td>₹{r['tds_inr']}</td><td><b>₹{r['net_inr']}</b></td><td>{r['status']}</td>
      <td>{'' if r['status'] == 'paid' else f'<form method=post action="/admin/payouts/{r["id"]}"><input name=reference placeholder="UTR / UPI ref" required><button>Mark paid</button></form>'}</td></tr>"""
                 for r in rows)
    return admin_page("Payouts", f"""<h1>Payouts</h1><div class=card><table>
<tr><th>Creator</th><th>Month</th><th>Gross</th><th>TDS</th><th>Net</th><th>Status</th><th></th></tr>{tr}</table></div>
<p class=muted>Deposit TDS and file TDS returns with your CA. Collect PAN before the first payout.</p>""", "payouts")


@router.post("/admin/payouts/{payout_id}", dependencies=[Depends(require_admin)])
def mark_paid(payout_id: int, reference: str = Form(...)):
    q("UPDATE payouts SET status='paid', reference=%s, paid_at=now(), paid_by=%s WHERE id=%s",
      (reference.strip(), current_user()["id"], payout_id))
    audit("payout_marked_paid", f"payout #{payout_id}", reference.strip())
    return RedirectResponse("/admin/payouts", status_code=303)


# ---------------- creator nudges ----------------

@router.post("/affiliates/nudges", dependencies=[Depends(require_key)])
def creator_nudges():
    n = 0
    for a in q("""SELECT * FROM affiliates WHERE status='invited' AND token IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.contact_id=affiliates.contact_id AND d.subject LIKE 'Reminder:%%')
                 AND created_at < now() - interval '3 days'"""):
        save_draft("affiliate", "email", "Reminder: your VyomQuant creator link is waiting",
                   f"Hi {a['name'].split()[0]}, your link activates as soon as you accept the agreement: "
                   f"{PUBLIC_URL}/contract/{a['token']}\n\nNarendra", contact_id=a["contact_id"])
        n += 1
    for a in q("""SELECT a.* FROM affiliates a WHERE a.status='active' AND a.contract_accepted_at < now() - interval '14 days'
                 AND NOT EXISTS (SELECT 1 FROM clicks c WHERE c.code=a.code)
                 AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.contact_id=a.contact_id AND d.subject LIKE 'Content ideas%%')"""):
        ideas = llm.creator_content_ideas({"name": a["name"], "platform": a["platform"], "about": a["notes"]})
        save_draft("affiliate", "email", "Content ideas for your VyomQuant link", ideas["body"], contact_id=a["contact_id"])
        n += 1
    return {"drafted": n}
