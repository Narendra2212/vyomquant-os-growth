"""VyomQuant Growth OS API. n8n schedules and triggers; this service holds the logic.

Every outbound message becomes a row in `drafts`, passes the compliance gate, and is sent
only after approval (or auto-approval for low-risk lifecycle emails, if enabled).
"""
import hashlib
import logging
from contextlib import asynccontextmanager
import hmac
import html
import json
import os
from datetime import date

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from . import (affiliates, compliance, dashboard, integrations, launch, llm, mailer, products,
               readiness, referrals, studio, team)
from .auth import audit, bootstrap_owner, current_user
from .ui import admin_page
from .common import (APP_URL, AUTO_APPROVE_ACTIVATION, DAILY_SEND_CAP, EVENT_SECRET,
                     MIN_CREATOR_SCORE, require_editor, require_key, save_draft)
from .db import one, q

@asynccontextmanager
async def lifespan(_app):
    from . import migrate
    from .safe import RedactingFilter

    # Installed on the root logger so no handler can emit an unredacted credential (R8.4).
    logging.getLogger().addFilter(RedactingFilter())
    migrate.run()
    bootstrap_owner()
    yield


#: The interactive docs publish every route name and payload shape. Harmless on a laptop,
#: an attack-surface map on a public host, so they stay off unless explicitly asked for.
#: Auth still guards every endpoint either way; this removes the map, not the lock.
_EXPOSE_DOCS = os.getenv("EXPOSE_API_DOCS", "false").strip().lower() == "true"

app = FastAPI(
    title="VyomQuant Growth OS",
    lifespan=lifespan,
    docs_url="/docs" if _EXPOSE_DOCS else None,
    redoc_url="/redoc" if _EXPOSE_DOCS else None,
    openapi_url="/openapi.json" if _EXPOSE_DOCS else None,
)
app.include_router(affiliates.router)
app.include_router(referrals.router)
app.include_router(launch.router)
app.include_router(dashboard.router)
app.include_router(integrations.router)
app.include_router(readiness.router)
app.include_router(products.router)
app.include_router(studio.router)
app.include_router(team.router)

JOIN_URL = f"{affiliates.PUBLIC_URL}/join"


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    """Send the bare domain to the dashboard instead of a JSON 404.

    Without this, visiting growth.vyomquant.in returns {"detail":"Not Found"}, because no
    route is registered on "/" and FastAPI answers every unmatched path that way. The guard
    on /admin then redirects a signed-out visitor to /login with next=/admin, so one
    hop lands either on the dashboard or on the sign-in form. 302 rather than 301 so no
    browser caches it if the entry point ever moves.
    """
    return RedirectResponse(url="/admin", status_code=302)


@app.get("/health")
def health():
    return {"ok": True}


# ---------------- 1. Creator discovery & scoring ----------------

class CreatorProfile(BaseModel):
    name: str
    channel_url: str
    platform: str
    email: str | None = None
    audience_size: int | None = None
    language: str = "en"
    description: str = ""
    recent_titles: list[str] = []


@app.post("/creators/ingest", dependencies=[Depends(require_key)])
def ingest_creators(profiles: list[CreatorProfile]):
    added, skipped = 0, 0
    for p in profiles:
        if one("SELECT 1 FROM contacts WHERE channel_url=%s", (p.channel_url,)):
            skipped += 1
            continue
        s = llm.score_creator(p.model_dump())
        notes = json.dumps({"red_flags": s.get("red_flags", []), "personal_hook": s.get("personal_hook")})
        q("""INSERT INTO contacts (kind,name,email,channel_url,platform,audience_size,language,score,
                 score_reason,stage,owner_notes,source)
             VALUES ('creator',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'discovery') ON CONFLICT DO NOTHING""",
          (p.name, p.email, p.channel_url, p.platform, p.audience_size, p.language,
           int(s.get("score", 0)), s.get("reason"),
           "researched" if s.get("score", 0) >= MIN_CREATOR_SCORE and not s.get("red_flags") else "lost",
           notes))
        added += 1
    return {"added": added, "skipped": skipped}


# ---------------- 2. Outreach sequences ----------------

@app.post("/outreach/draft-due", dependencies=[Depends(require_key)])
def draft_due_outreach(limit: int = 15):
    """First touches for researched creators with an email; follow-ups 4 and 7 days later."""
    due = q("""
      SELECT c.*, coalesce(max(d.sequence_step), -1) AS last_step, max(d.sent_at) AS last_sent
      FROM contacts c LEFT JOIN drafts d ON d.contact_id=c.id AND d.kind IN ('outreach','followup')
      WHERE c.kind='creator' AND c.email IS NOT NULL
        AND c.stage IN ('researched','contacted')
        AND c.email NOT IN (SELECT email FROM suppression)
        AND NOT EXISTS (SELECT 1 FROM drafts p WHERE p.contact_id=c.id AND p.status IN ('pending','approved'))
      GROUP BY c.id
      HAVING (coalesce(max(d.sequence_step), -1) = -1)
          OR (max(d.sequence_step) = 0 AND max(d.sent_at) < now() - interval '4 days')
          OR (max(d.sequence_step) = 1 AND max(d.sent_at) < now() - interval '7 days')
      ORDER BY c.score DESC LIMIT %s""", (limit,))
    created = []
    for c in due:
        step = c["last_step"] + 1
        hook = json.loads(c["owner_notes"] or "{}").get("personal_hook")
        d = llm.draft_outreach({"name": c["name"], "platform": c["platform"], "language": c["language"],
                                "personal_hook": hook, "channel_url": c["channel_url"]}, step)
        row = save_draft("outreach" if step == 0 else "followup", "email", d["subject"],
                         d["body"].replace("{{join_url}}", JOIN_URL),
                         contact_id=c["id"], step=step)
        q("UPDATE contacts SET stage='drafted', updated_at=now() WHERE id=%s AND stage='researched'", (c["id"],))
        created.append(row)
    return {"drafted": len(created)}


# ---------------- 3. Approval inbox (human in the loop) ----------------

@app.get("/approvals", response_class=HTMLResponse, dependencies=[Depends(require_editor)])
def approvals():
    rows = q("""SELECT d.*, c.name, c.email, c.score FROM drafts d LEFT JOIN contacts c ON c.id=d.contact_id
                WHERE d.status='pending' ORDER BY d.created_at LIMIT 100""")
    cards = []
    for r in rows:
        comp = r["compliance"] or {}
        warn = "".join(f"<li>{html.escape(w['rule'])}: {html.escape(w['match'])}</li>" for w in comp.get("warnings", []))
        cards.append(f"""<div class=card><div class=muted>#{r['id']} Â· {r['kind']} Â· {r['channel']}
          {('Â· to ' + html.escape(r['name'] or '') + ' &lt;' + html.escape(r['email'] or '') + '&gt; Â· score ' + str(r['score'])) if r['email'] else ''}</div>
          <form method=post action="/approvals/{r['id']}">
          <input name=subject value="{html.escape(r['subject'] or '')}">
          <textarea name=body rows=10>{html.escape(r['body'])}</textarea>
          {'<ul class=muted>' + warn + '</ul>' if warn else ''}
          <button name=action value=approve class=ok>Approve</button>
          <button name=action value=reject class=bad>Reject</button></form></div>""")
    body = f"""<h1>Approvals <span class=muted>({len(rows)} waiting)</span></h1>
    <p class=muted>Content drafts are easier to review with previews in the <a href="/admin/studio">content studio</a>.</p>
    {''.join(cards) or '<div class=card>Inbox zero.</div>'}"""
    return admin_page("Approvals", body, "approvals", len(rows))


@app.post("/approvals/{draft_id}", dependencies=[Depends(require_editor)])
async def decide(draft_id: int, request: Request):
    form = await request.form()
    action, body, subject = form.get("action"), form.get("body", ""), form.get("subject", "")
    if action == "approve":
        d = one("SELECT channel, kind FROM drafts WHERE id=%s", (draft_id,))
        res = compliance.check(body, d["channel"], d["kind"])
        if not res.ok:  # edits are re-checked
            raise HTTPException(400, f"Blocked by compliance: {res.blocking}")
        q("UPDATE drafts SET status='approved', body=%s, subject=%s, decided_at=now(), decided_by=%s WHERE id=%s",
          (res.fixed_text or body, subject, current_user()["id"], draft_id))
    else:
        q("UPDATE drafts SET status='rejected', decided_at=now(), decided_by=%s WHERE id=%s", (current_user()["id"], draft_id))
    audit(f"draft_{'approved' if action == 'approve' else 'rejected'}", f"draft #{draft_id}")
    return RedirectResponse("/approvals", status_code=303)


# ---------------- 4. Sending (email) ----------------

@app.post("/send/approved", dependencies=[Depends(require_key)])
def send_approved():
    sent_today = one("SELECT count(*) n FROM drafts WHERE sent_at::date = current_date AND channel='email'")["n"]
    budget = max(0, DAILY_SEND_CAP - sent_today)
    rows = q("""SELECT d.*, coalesce(c.email, d.compliance->>'to') AS to_email FROM drafts d
                LEFT JOIN contacts c ON c.id=d.contact_id
                WHERE d.channel='email' AND d.status IN ('approved','auto_approved')
                ORDER BY d.created_at LIMIT %s""", (budget,))
    sent, failed = 0, 0
    for r in rows:
        to = r["to_email"]
        if not to or one("SELECT 1 FROM suppression WHERE email=%s", (to.lower(),)):
            q("UPDATE drafts SET status='failed', reviewer_note='suppressed or no address' WHERE id=%s", (r["id"],))
            continue
        try:
            mailer.send_email(to, r["subject"] or "VyomQuant", r["body"])
            q("UPDATE drafts SET status='sent', sent_at=now() WHERE id=%s", (r["id"],))
            if r["contact_id"]:
                q("UPDATE contacts SET stage='contacted', updated_at=now() WHERE id=%s AND stage IN ('drafted','researched')",
                  (r["contact_id"],))
            sent += 1
        except Exception as e:  # noqa: BLE001
            q("UPDATE drafts SET status='failed', reviewer_note=%s WHERE id=%s", (str(e)[:500], r["id"]))
            failed += 1
    return {"sent": sent, "failed": failed, "cap_remaining": budget - sent}


@app.get("/unsubscribe", response_class=PlainTextResponse)
@app.post("/unsubscribe", response_class=PlainTextResponse)
def unsubscribe(e: str, t: str):
    if not mailer.verify_unsub(e, t):
        raise HTTPException(400, "invalid link")
    q("INSERT INTO suppression (email, reason) VALUES (%s,'unsubscribed') ON CONFLICT DO NOTHING", (e.lower(),))
    q("UPDATE contacts SET stage='do_not_contact' WHERE lower(email)=%s", (e.lower(),))
    return "You're unsubscribed. You won't hear from us again."


# ---------------- 5. Product events → lifecycle nudges ----------------

@app.post("/events")
async def product_event(request: Request, x_signature: str = Header(default="")):
    raw = await request.body()
    expected = hmac.new(EVENT_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not EVENT_SECRET or not hmac.compare_digest(expected, x_signature):
        raise HTTPException(401, "bad signature")
    ev = json.loads(raw)
    q("INSERT INTO product_events (user_email, event, props) VALUES (%s,%s,%s)",
      (ev["email"].lower(), ev["event"], json.dumps(ev.get("props", {}))))
    email, props, result = ev["email"].lower(), ev.get("props", {}), {}
    if ev["event"] == "signed_up":
        if props.get("marketing_consent"):
            q("INSERT INTO consent (email, marketing, source) VALUES (%s,true,'signup') ON CONFLICT (email) DO UPDATE SET marketing=true",
              (email,))
        result["attribution"] = affiliates.attribute_signup(email, props)
    elif ev["event"] == "payment_succeeded":
        result["commission"] = affiliates.on_payment(email, str(props["payment_id"]), props["amount_inr"], props.get("plan"))
    elif ev["event"] == "refunded":
        affiliates.on_refund(str(props["payment_id"]))
    return {"ok": True, **result}


NUDGE_SQL = {
    "no_backtest": """SELECT DISTINCT s.user_email FROM product_events s WHERE s.event='signed_up'
        AND s.occurred_at < now()-interval '24 hours' AND s.occurred_at > now()-interval '14 days'
        AND NOT EXISTS (SELECT 1 FROM product_events b WHERE b.user_email=s.user_email AND b.event='backtest_run')""",
    "no_paper": """SELECT DISTINCT s.user_email FROM product_events s WHERE s.event='backtest_run'
        AND s.occurred_at < now()-interval '48 hours'
        AND NOT EXISTS (SELECT 1 FROM product_events b WHERE b.user_email=s.user_email AND b.event='paper_deployed')""",
    "paper_7d": """SELECT DISTINCT s.user_email FROM product_events s WHERE s.event='paper_deployed'
        AND s.occurred_at < now()-interval '7 days'
        AND NOT EXISTS (SELECT 1 FROM product_events b WHERE b.user_email=s.user_email AND b.event='subscribed')""",
    "churn_risk": """SELECT DISTINCT s.user_email FROM product_events s WHERE s.event='subscribed'
        AND NOT EXISTS (SELECT 1 FROM product_events b WHERE b.user_email=s.user_email
                        AND b.event<>'subscribed' AND b.occurred_at > now()-interval '10 days')
        AND NOT EXISTS (SELECT 1 FROM product_events x WHERE x.user_email=s.user_email AND x.event='cancelled')""",
}


@app.post("/activation/run", dependencies=[Depends(require_key)])
def run_activation(max_per_nudge: int = 50):
    created = {}
    for nudge, sql in NUDGE_SQL.items():
        users = q(f"""{sql} AND s.user_email NOT IN (SELECT email FROM suppression)
                  AND NOT EXISTS (SELECT 1 FROM nudges_sent n WHERE n.user_email=s.user_email AND n.nudge=%s)
                  LIMIT %s""", (nudge, max_per_nudge))
        if not users:
            continue
        # One LLM call per nudge type; personalise only with the safe greeting.
        tpl = llm.draft_activation(nudge, {"cta_base": APP_URL})
        for u in users:
            body = tpl["body"].replace("{{cta_url}}", APP_URL)
            row = save_draft("activation", "email", tpl["subject"], body, auto=AUTO_APPROVE_ACTIVATION)
            q("UPDATE drafts SET compliance = compliance || %s WHERE id=%s",
              (json.dumps({"to": u["user_email"]}), row["id"]))
            q("INSERT INTO nudges_sent (user_email, nudge) VALUES (%s,%s) ON CONFLICT DO NOTHING",
              (u["user_email"], nudge))
        created[nudge] = len(users)
    return {"created": created}


# ---------------- 6. Content engine ----------------

class ContentReq(BaseModel):
    topic: str
    channels: list[str] = ["x", "linkedin", "telegram", "instagram", "youtube_short", "reddit"]


@app.post("/content/draft", dependencies=[Depends(require_key)])
def content_draft(req: ContentReq):
    out = []
    for ch in req.channels:
        d = llm.draft_content(req.topic, ch)
        out.append(save_draft("content", ch, d.get("title"), d["body"]))
    return {"drafts": out}


@app.get("/content/approved", dependencies=[Depends(require_key)])
def content_approved(channel: str):
    """n8n pulls approved posts to publish via its native X/Telegram/LinkedIn nodes."""
    rows = q("""SELECT id, subject, body FROM drafts WHERE kind='content' AND channel=%s AND status='approved'
                AND (scheduled_at IS NULL OR scheduled_at <= now())
                ORDER BY coalesce(scheduled_at, decided_at) LIMIT 5""", (channel,))
    return rows


@app.post("/content/{draft_id}/published", dependencies=[Depends(require_key)])
def mark_published(draft_id: int):
    q("UPDATE drafts SET status='sent', sent_at=now() WHERE id=%s", (draft_id,))
    return {"ok": True}


# ---------------- 7. Inbound replies ----------------

class Reply(BaseModel):
    from_email: str
    text: str


@app.post("/replies/classify", dependencies=[Depends(require_key)])
def classify(reply: Reply):
    c = llm.classify_reply(reply.text)
    email = reply.from_email.lower()
    stage = {"interested": "interested", "question": "replied", "not_now": "replied",
             "not_interested": "lost", "unsubscribe": "do_not_contact"}.get(c["intent"])
    if c["intent"] == "unsubscribe":
        q("INSERT INTO suppression (email, reason) VALUES (%s,'unsubscribed') ON CONFLICT DO NOTHING", (email,))
    if stage:
        q("UPDATE contacts SET stage=%s, updated_at=now() WHERE lower(email)=%s", (stage, email))
        # Stop the sequence: cancel queued follow-ups for this contact.
        q("""UPDATE drafts SET status='rejected', reviewer_note='contact replied'
             WHERE status IN ('pending','approved') AND contact_id IN (SELECT id FROM contacts WHERE lower(email)=%s)""",
          (email,))
    contact = one("SELECT id FROM contacts WHERE lower(email)=%s", (email,))
    if c.get("suggested_reply") and c["intent"] in ("interested", "question"):
        save_draft("reply", "email", "Re: VyomQuant", c["suggested_reply"],
                   contact_id=contact["id"] if contact else None)
    return c


# ---------------- 8. Weekly growth report ----------------

@app.post("/report/weekly", dependencies=[Depends(require_key)])
def weekly_report():
    metrics = {
        "funnel_30d": one("SELECT * FROM funnel_last_30d"),
        "new_signups_7d": one("SELECT count(DISTINCT user_email) n FROM product_events WHERE event='signed_up' AND occurred_at>now()-interval '7 days'")["n"],
        "creator_pipeline": q("SELECT stage, count(*) n FROM contacts WHERE kind='creator' GROUP BY stage"),
        "emails_sent_7d": one("SELECT count(*) n FROM drafts WHERE status='sent' AND sent_at>now()-interval '7 days'")["n"],
        "reply_rate_7d": one("""SELECT round(100.0*count(*) FILTER (WHERE stage IN ('replied','interested','onboarded'))
                                 / nullif(count(*) FILTER (WHERE stage<>'researched'),0),1) pct
                                FROM contacts WHERE kind='creator' AND updated_at>now()-interval '30 days'""")["pct"],
        "pending_approvals": one("SELECT count(*) n FROM drafts WHERE status='pending'")["n"],
        "creator_program": one("""SELECT count(*) FILTER (WHERE status='applied') applied, count(*) FILTER (WHERE status='invited') invited,
                                   count(*) FILTER (WHERE status='active') active FROM affiliates"""),
        "creator_revenue_30d": one("""SELECT count(DISTINCT p.user_email) paid_users, coalesce(sum(p.amount_inr),0) revenue_inr
                                      FROM payments p JOIN attributions t ON t.user_email=p.user_email
                                      WHERE t.kind='affiliate' AND t.status='valid' AND p.refunded_at IS NULL
                                        AND p.paid_at > now()-interval '30 days'"""),
        "top_creators": q("SELECT name, clicks, signups, paid_users FROM affiliate_stats WHERE status='active' ORDER BY paid_users DESC, signups DESC LIMIT 5"),
        "referral_signups_30d": one("SELECT count(*) n FROM attributions WHERE kind='referral' AND attributed_at > now()-interval '30 days'")["n"],
        "launch_progress": q("SELECT status, count(*) n FROM launch_platforms GROUP BY status"),
        "compliance_blocks_7d": one("SELECT count(*) n FROM drafts WHERE status='rejected' AND (compliance->>'ok')='false' AND created_at>now()-interval '7 days'")["n"],
    }
    narrative = llm.write_report(metrics)
    q("INSERT INTO reports (period, metrics, narrative) VALUES (%s,%s,%s)",
      (f"week-{date.today().isoformat()}", json.dumps(metrics, default=str), narrative))
    return {"metrics": metrics, "narrative": narrative}

