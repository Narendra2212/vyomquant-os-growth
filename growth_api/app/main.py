"""VyomQuant Growth OS API. n8n schedules and triggers; this service holds the logic.

Every outbound message becomes a row in `drafts`, passes the compliance gate, and is sent
only after approval (or auto-approval for low-risk lifecycle emails, if enabled).
"""
import hashlib
import importlib
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
import hmac
import html
import json
import os
from datetime import date, datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from . import (affiliates, feedbackui, autopilot, blog, blogui, engageui, knowledge, postizui, publicapi, reviewui, storyboardui, engines, workspaces, legal, pipeline, compliance, creative, dashboard, ingest, integrations, jobs, launch,
               llm, linking, mailer, media, notify, obsdevice, portal, products, publishing,
               readiness, referrals, saaslink, socialui, studio, tasks, team,
               videostudio)
from .auth import audit, bootstrap_owner, current_user, is_https
from .ui import admin_page
from .common import (APP_URL, AUTO_APPROVE_ACTIVATION, DAILY_SEND_CAP, EVENT_SECRET,
                     MIN_CREATOR_SCORE, require_editor, require_key, save_draft)
from .db import one, q

#: The tag that tells the two systems apart in Shared_Sentry_Project (R20.1, R20.4).
#:
#: It must be a key of `errors.SYSTEMS`, which is what the Error_Bridge reads back to label an
#: issue's origin: a tag this side and a lookup the other side are one vocabulary, and an issue
#: tagged with anything else renders as `errors.UNKNOWN`. A test asserts the membership rather
#: than importing the value from `errors`, because the two agreeing is the thing being checked.
SENTRY_SYSTEM_TAG = "growth-os"


def init_sentry() -> bool:
    """Start error reporting when `SENTRY_DSN` is set; do nothing when it is not (R20.1).

    Returns whether the SDK was initialised, so a test can assert both branches rather than
    inspecting SDK internals.

    **Absent configuration is a no-op, not a failure.** A developer running this on a laptop has
    no DSN, and a missing one must not keep the application from starting -- which is also why
    `sentry_sdk` is imported inside the function: the module is a runtime dependency, but an
    import error in it should disable error reporting rather than take down every route.

    `send_default_pii=False` is explicit rather than relied upon. The default is already False,
    but this application holds creator email addresses and payout data, and the cost of that
    default changing under us in a later SDK release is PII leaving the host. R8.2 and R8.3 keep
    credentials out of messages; this keeps subject data out of events.

    **Maintenance note, found by running it.** sentry-sdk 2.77 emits a DeprecationWarning for
    `send_default_pii` and points at a `data_collection` option instead. The option still works
    and is still honoured, and `requirements.txt` pins `sentry-sdk==2.*`, so it will keep working
    for the life of that pin -- deprecations of this kind are removed in a major. When the pin
    moves to 3.x, this is the line that has to change, and the PII default is the reason it
    matters rather than a style preference.
    """
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        log.info("sentry: no SENTRY_DSN set, error reporting disabled")
        return False
    try:
        import sentry_sdk
    except Exception:  # noqa: BLE001 - reporting is not worth a failed boot
        log.exception("sentry: sentry-sdk is not importable, error reporting disabled")
        return False
    try:
        sentry_sdk.init(
            dsn=dsn,
            send_default_pii=False,
            traces_sample_rate=0.0,
            environment=os.getenv("SENTRY_ENVIRONMENT", "production").strip() or "production",
        )
        sentry_sdk.set_tag("system", SENTRY_SYSTEM_TAG)
    except Exception:  # noqa: BLE001 - same reasoning; a bad DSN must not stop the boot
        log.exception("sentry: initialisation failed, error reporting disabled")
        return False
    log.info("sentry: initialised with system=%s", SENTRY_SYSTEM_TAG)
    return True


@asynccontextmanager
async def lifespan(_app):
    from . import migrate
    from .safe import RedactingFilter

    # Installed on the root logger so no handler can emit an unredacted credential (R8.4).
    # Before Sentry, deliberately: the SDK attaches its own logging integration, and the filter
    # must already be on the root logger so a breadcrumb cannot carry an unredacted credential.
    logging.getLogger().addFilter(RedactingFilter())
    init_sentry()
    migrate.run()
    # Settings entered in the UI (/admin/pipeline/setup) override the environment. Applied
    # before connectors register, so a platform switched on in the UI is live from boot.
    from . import settings as ui_settings
    try:
        ui_settings.refresh(force=True)
    except Exception:  # noqa: BLE001 - a settings problem must not stop the app booting
        log.exception("settings: could not apply stored settings")
    bootstrap_owner()
    # Populate jobs.HANDLERS at start rather than on the first tick, so an import error in a
    # handler module appears in the startup log where a deploy is being watched, instead of
    # fifteen minutes later inside whichever n8n run happened to call POST /jobs/run.
    jobs.register_handlers()
    # Agent definitions are data in this database. Seeding is safe on every start and never
    # touches one a person has changed.
    agents_worker.setup()
    # Publish the enabled platform connectors into `publishing.CONNECTORS`. Both calls are
    # idempotent and both are deliberately *after* migrate.run(), because a provider reads the
    # tables 023 adds.
    #
    # Registration happens at startup rather than at import so the set reflects the environment
    # the process actually has: `connectors.register()` registers only the platforms whose
    # <PLATFORM>_PUBLISH_ENABLED is on, and `publishing._dispatch_publish` renders a missing key
    # as "no connector is configured" with the platform's own setup note. That is the right
    # message for a platform nobody has switched on, and it is only correct if the dict is built
    # from live configuration.
    from . import connectors, social
    log.info("platform connectors live: %s", connectors.register() or "none")
    log.info("social providers registered: %s", social.register() or "none")
    # Light content steps (video research/script/SEO, carousel, filing) within seconds rather
    # than on n8n's 15-minute tick. See fastlane.py.
    from . import fastlane
    fastlane.start()
    yield
    fastlane.stop()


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


#: Sent on every response. The pages load nothing from other origins (no CDN scripts, fonts or
#: styles), so scripts, styles and connections are limited to this site; inline script and
#: style stay allowed because the server-rendered pages use them. Images and media may come from
#: https (presigned S3 links, platform thumbnails). Nothing may frame the app (clickjacking).
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; "
        "media-src 'self' blob: https:; font-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"),
}


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Hardening headers on every response, without overriding a route that set its own."""
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if is_https(request):
        # Browsers then refuse plain http for this host for a year, so a network attacker
        # cannot strip TLS on a later visit.
        response.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
    return response


@app.middleware("http")
async def _apply_ui_settings(request: Request, call_next):
    """Pick up settings saved in the UI. At most one indexed query per REFRESH_SECONDS."""
    from starlette.concurrency import run_in_threadpool

    from . import settings as ui_settings
    if time_since_settings_check() >= ui_settings.REFRESH_SECONDS:
        try:
            await run_in_threadpool(ui_settings.refresh)
        except Exception:  # noqa: BLE001
            log.exception("settings refresh failed")
    return await call_next(request)


def time_since_settings_check() -> float:
    import time as _time

    from . import settings as ui_settings
    return _time.monotonic() - ui_settings._checked_at


app.include_router(affiliates.router)
app.include_router(portal.router)
app.include_router(referrals.router)
app.include_router(launch.router)
app.include_router(dashboard.router)
app.include_router(integrations.router)
app.include_router(readiness.router)
app.include_router(products.router)
app.include_router(studio.router)
app.include_router(team.router)
app.include_router(notify.router)
app.include_router(jobs.router)
app.include_router(tasks.router)
app.include_router(media.router)
app.include_router(publishing.router)
# The destination-governance surface for Reddit, X, Discord and Telegram. Separate from
# `publishing.router` on purpose: that one owns the approval queue and keeps owning it, and this
# one owns accounts, destinations and community rules. One approval queue, two screens that do
# different jobs.
app.include_router(socialui.router)
app.include_router(autopilot.router)
app.include_router(pipeline.router)
# Results -> What the AI learned: the feedback loop from post results to the generators.
app.include_router(feedbackui.router)
app.include_router(legal.router)
app.include_router(blog.router)
app.include_router(blogui.router)
app.include_router(linking.router)
app.include_router(saaslink.router)
# Creative production: the studio pages and the Vizard/Adobe orchestration, then the OBS device
# surface. `obsdevice` is included separately rather than folded into `creative` because its
# agent-facing routes authenticate with a device token instead of a session, and keeping that
# boundary visible in the router list is worth one more line here.
app.include_router(creative.router)
app.include_router(obsdevice.router)
# The FFmpeg pipeline's operator surface. `video.py` holds the stages and stays free of HTML, the
# same split `veo.py`/`veostudio.py` already uses. Until this router existed `video.create_project`
# had no callers, so a `video_projects` row -- which is what every campaign dropdown in the
# creative studio selects from -- could only be made by hand in SQL.
# Before videostudio: /admin/video/scene/... must not be read as /admin/video/{project_id}/...
app.include_router(storyboardui.router)
app.include_router(engines.router)
app.include_router(videostudio.router)
app.include_router(publicapi.router)
app.include_router(engageui.router)
app.include_router(knowledge.router)
app.include_router(postizui.router)
app.include_router(reviewui.router)
app.include_router(workspaces.router)

from .crypto_news import routes as crypto_news_routes
app.include_router(crypto_news_routes.router)

from .agents import worker as agents_worker  # noqa: E402
from .agents.api import pages as company_pages  # noqa: E402
from .agents.api import rest as company_rest  # noqa: E402

app.include_router(company_rest.router)
app.include_router(company_pages.router)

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

@app.get("/approvals", dependencies=[Depends(require_editor)])
def approvals():
    """Merged into the one Review inbox, which lists these drafts beside social posts."""
    return RedirectResponse("/admin/pipeline/review#drafts", status_code=303)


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
    return RedirectResponse("/admin/pipeline/review#drafts", status_code=303)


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
#
# Event_Ingest (Requirements 1.3, 1.4, 2.7, 3.2, 3.6). The payload contract lives in `ingest.py`
# so it can be tested without an HTTP client; what stays here is the router's three jobs -- verify
# the signature over the raw bytes, commit the Event_Store row, dispatch -- in that order, which
# is the order the requirements are written in.

log = logging.getLogger(__name__)


def _late(module: str, attribute: str):
    """Resolve `growth_api.app.<module>.<attribute>` at dispatch time rather than at import.

    Three names in the dispatch table below are not written yet: `linking.record_relationship`
    (task 9.1), `crmsync.enqueue` (task 15.3) and `affiliates.retry_deferred` (task 7.3). A
    module-level `from . import linking` would make this file unimportable and take every route
    in the application down with it, so the import is deferred to the moment the handler is
    actually called -- inside the `try` that already exists for a handler that raises.

    That is the whole judgement here: `ModuleNotFoundError` and `AttributeError` are exceptions
    like any other, so **a handler that does not exist yet behaves exactly like a handler that
    raised** -- 200, a log line, the Event_Store row intact, and a `deferred_commissions` row
    where the handler was the Commission_Engine. The alternatives were both worse. A stub that
    returns successfully would record success for work nobody did, and the day task 9.1 landed
    nobody would know which relationships were silently dropped in the meantime. A guard that
    skipped the handler when the module was absent would be the same lie with a branch in front
    of it. Failing loudly into the path built for failure costs nothing and leaves the event
    replayable from Event_Store.
    """
    return getattr(importlib.import_module("." + module, __package__), attribute)


def _payload(ev: ingest.Accepted) -> dict:
    """The accepted event as one dict, which is what the not-yet-written handlers are handed.

    `linking.record_relationship(payload)` is documented as taking a payload (design §9), and
    `011_relationship_and_flagged.sql` records why the whole envelope and not `props` alone: the
    referred user's address arrives as the **top-level** `email`, and that is the key the
    `attributions` row is written under.

    `crmsync.enqueue` has no documented signature at all -- the design names it in the dispatch
    table while §15 defines only `sync_person(email, *, name, subscription_state)` -- so it is
    handed the same dict. One argument carrying everything the handler could want is the shape
    least likely to need this file edited when task 15.3 lands.
    """
    return {"event_id": ev.event_id, "event": ev.event, "email": ev.email, "props": ev.props}


def _dispatch_signed_up(ev: ingest.Accepted) -> dict:
    """Consent, then attribution labelling (R13.5, R13.7).

    `attribute_signup` is **analytics labelling only** and is deliberately not wired so that it
    can create a commission: the `attributions` row it writes carries `source = 'click'` by
    `011`'s default, and `on_payment` pays only on a `source = 'relationship'` row (R13.1, R13.2).
    The money comes from `referral_linked` and from nowhere else.
    """
    if ev.props.get("marketing_consent"):
        q("INSERT INTO consent (email, marketing, source) VALUES (%s,true,'signup') "
          "ON CONFLICT (email) DO UPDATE SET marketing=true", (ev.email,))
    return {"attribution": affiliates.attribute_signup(ev.email, ev.props)}


def _dispatch_payment(ev: ingest.Accepted) -> dict:
    """Commission_Engine.on_payment, with the Money_Amount read by the one reader there is.

    `ingest.money_of` is where a payload becomes a `Money`, and it is also where task 5.3 plugs
    the legacy `props.amount_inr` branch in -- so the day that branch lands, this call site does
    not change. `on_payment` refuses a bare number by raising `TypeError`, which is what keeps the
    "the old payload is in INR" assumption in the one place that knows it instead of spread across
    the route.
    """
    return {"commission": affiliates.on_payment(
        ev.email, str(ev.props["payment_id"]), ingest.money_of(ev.props),
        ev.props.get("plan"), ingest.time_of(ev.props.get("paid_at")))}


def _on_refund(payment_id: str, refunded_at: datetime | None) -> None:
    """Adapter over `affiliates.on_refund`, which does not take the refund timestamp yet.

    **SEAM (task 7.2).** R2.4 requires a refund timestamp and `ingest` validates it, so the value
    is in hand at this point. `on_refund` is still `on_refund(payment_id)` and stamps
    `payments.refunded_at = now()`, which is the *ingest* time and not the refund time -- a
    difference that matters for the refund count R5.3 reconciles over a date range.

    The timestamp is therefore read at the call site, passed in here, and dropped in this one
    place, with the call that replaces this function spelled out below:

        affiliates.on_refund(payment_id, refunded_at)        # task 7.2

    Closing the seam is deleting this function and calling that. `del` rather than an unused
    argument, so that the drop reads as deliberate to a person and to a linter.
    """
    del refunded_at
    affiliates.on_refund(payment_id)


def _dispatch_refund(ev: ingest.Accepted) -> dict:
    """Commission_Engine.on_refund (R11.1-R11.3). Nothing is added to the response body: a refund
    has no outcome the bridge can act on, and `on_refund` returns none."""
    _on_refund(str(ev.props["payment_id"]), ingest.time_of(ev.props.get("refunded_at")))
    return {}


def _dispatch_relationship(ev: ingest.Accepted) -> dict:
    """Record the relationship (R2.6, R8.1), then sweep the payments that were waiting for it.

    Record first, sweep second, and not the other way round: the sweep's whole job is to find the
    payments whose relationship has now arrived (R3.5), and a sweep that ran first would find
    nothing. If `record_relationship` is missing the sweep never runs, which is the correct
    consequence rather than a gap -- and `retry_deferred` is scheduled hourly (task 7.3), so a
    sweep missed here is picked up on the next run without an event being lost.
    """
    _late("linking", "record_relationship")(_payload(ev))
    _late("affiliates", "retry_deferred")()
    return {}


def _dispatch_crm(ev: ingest.Accepted) -> dict:
    """R19.1, R19.2: a plan or subscription-state change is pushed to the CRM."""
    _late("crmsync", "enqueue")(_payload(ev))
    return {}


#: The dispatch table (design §2). Keyed on the event name; **an event name absent from it is
#: recorded only**, which is one rule covering two cases -- the recognised names that trigger
#: nothing (`backtest_run`, `paper_deployed`, `trial_started`, `trial_ended`, `last_active`) and
#: every unknown name parked under R2.7.
#:
#: The design's table has a sixth row, "profile change → crmsync.enqueue" (R19.1), with no event
#: name in R2.1-R2.2 to carry it. `plan_changed`, `subscribed` and `cancelled` are the three
#: profile changes the vocabulary does name, and they are here; a change to a name or an address
#: alone would arrive under a name the vocabulary has no member for, and R2.7 then parks it. That
#: gap is the vocabulary's to close, not this table's -- inventing a `profile_changed` entry here
#: would dispatch on a name Event_Ingest is required to treat as unknown.
DISPATCH: dict[str, Callable[[ingest.Accepted], dict]] = {
    "signed_up": _dispatch_signed_up,
    "payment_succeeded": _dispatch_payment,
    "refunded": _dispatch_refund,
    "referral_linked": _dispatch_relationship,
    "plan_changed": _dispatch_crm,
    "subscribed": _dispatch_crm,
    "cancelled": _dispatch_crm,
}

#: The events whose handler *is* the Commission_Engine, and so the events whose handler failure
#: has money behind it. Both require `props.payment_id` (R2.3, R2.4), which is what gives the
#: deferral row below its key -- `deferred_commissions.payment_id` is the primary key.
COMMISSION_ENGINE_EVENTS = frozenset({"payment_succeeded", "refunded"})

#: Reason recorded on a deferral written because the Commission_Engine handler itself failed.
#: `006`'s `deferred_commissions_reason_check` admits exactly `no_relationship` and
#: `fx_unavailable`, and neither names "the handler raised" -- so the row borrows the reason that
#: routes it correctly rather than the one that would be a truthful lie. `no_relationship` is the
#: deferral `retry_deferred` resolves by re-running the commission decision for that payment
#: (task 7.3), which is exactly the recovery a crashed `on_payment` needs; `fx_unavailable` would
#: send it to the rate lookup instead. `last_error` carries what actually happened.
_DISPATCH_DEFER_REASON = "no_relationship"


def _dispatch_error(exc: BaseException) -> str:
    """Text for `deferred_commissions.last_error`: a fixed sentence and an exception type name.

    Not `safe.safe_detail`, and the reason is worth recording: its `Reason` vocabulary describes
    *outbound product* failures, and none of its eleven members describes a dispatch handler
    raising -- borrowing `PROBE_ERROR` would put the word "probe" in front of an admin reading a
    commission deferral. What is kept is the rule that makes `safe_detail` safe: there is no
    message parameter, the template is fixed, and the only varying part is a type *name*. A
    payload value, a credential or an origin has no way through (R8.2, R8.3).
    """
    return "Event dispatch failed after the Event_Store commit. (" + type(exc).__name__ + ")"


def _record_dispatch_failure(ev: ingest.Accepted, exc: BaseException) -> None:
    """A handler failed after the commit: log it, and defer the money (R1.4, R3.5).

    The Event_Store row is already durable, so the event is not lost -- that is the ordering the
    whole route is built around. What a log line alone would lose is the *obligation*: a
    `payment_succeeded` whose handler died has revenue behind it and nothing scheduled to look at
    it again. `deferred_commissions` is the table the hourly retry sweep reads, so a row there is
    the difference between "retried within the hour" and "noticed at the next reconciliation, if
    anyone reads it".

    For `refunded` the row is written too, because `on_refund` is equally the Commission_Engine and
    the design's error table makes no distinction. It is worth being exact about what that row then
    means: not "this refund is deferred" -- a *refund* deferral is a `deferred_refunds` row and
    belongs to `on_refund` itself (task 7.2) -- but "this payment's commission state is unresolved,
    look at it again". The sweep re-deciding a commission for a payment our books do not show as
    refunded is consistent with what Growth_OS actually knows, and the refund event is still in
    Event_Store to be replayed.
    """
    # `log.exception` so the traceback reaches the operator; the root logger carries
    # `safe.RedactingFilter`, installed in the lifespan, so no declared credential can appear in
    # the rendered line. The event name is attacker-supplied text and is already stored in
    # Event_Store; `props` is deliberately not logged.
    log.exception("event dispatch failed: event=%r event_id=%r", ev.event, ev.event_id)
    if ev.event not in COMMISSION_ENGINE_EVENTS:
        return
    payment_id = ev.props.get("payment_id")
    if not isinstance(payment_id, str) or not payment_id.strip():
        return  # unreachable: R2.3 and R2.4 make it required, and a deferral needs its key
    # `affiliates._defer` rather than a second copy of the insert here. Private by convention and
    # called anyway, because that function owns `ON CONFLICT (payment_id) DO NOTHING` and the
    # "first reason recorded wins" rule; a router holding its own copy of those is how two
    # writers of one table come to disagree. Promote it to a public name when task 7.3 adds the
    # second caller outside this module.
    affiliates._defer(payment_id, ev.email, _DISPATCH_DEFER_REASON, _dispatch_error(exc))


@app.post("/events")
async def product_event(request: Request, response: Response, x_signature: str = Header(default="")):
    """Event_Ingest: verify, commit, dispatch -- in that order (R1.3, R1.4, R2.7, R3.2, R3.6).

    **The signature is checked over the raw bytes, before anything is parsed or written.** A
    mismatch writes *nothing at all* -- no Event_Store row (R1.3) and no dead-letter row either,
    because a table an admin reads that an unauthenticated request can write to is not a
    dead-letter store, it is an unauthenticated write endpoint.

    **One statement commits the row and answers the duplicate question.** `ON CONFLICT (event_id)
    WHERE event_id IS NOT NULL DO NOTHING ... RETURNING id` returns a row when the insert was new
    and nothing when `uq_product_events_event_id` already held the id, so R1.4's durability and
    R3.2's de-duplication come out of a single round trip with no race between a check and a
    write. The `WHERE` clause is not optional and not decoration: that index is partial, and
    PostgreSQL will not infer a partial index as a conflict arbiter from the bare form -- `ON
    CONFLICT (event_id) DO NOTHING` raises *"no unique or exclusion constraint matching the ON
    CONFLICT specification"* against it.

    **Dispatch happens after the commit, and only for a new row.** `db.q` opens, commits and
    closes a connection per statement, so there is no transaction spanning the two and no way for
    a handler to roll the record back. A duplicate dispatches nothing, which is what makes a
    retrying bridge safe at the top of the stack and not only at the commission index.
    """
    raw = await request.body()
    expected = hmac.new(EVENT_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    if not EVENT_SECRET or not hmac.compare_digest(expected, x_signature):
        raise HTTPException(401, "bad signature")

    try:
        accepted = ingest.ingest(raw)
    except ingest.Rejected as exc:
        # Exactly one dead-letter row per rejection (R3.6): `ingest()` writes none, by contract,
        # so this is the only call and "exactly one" is a property of there being one caller.
        ingest.dead_letter(raw, exc.reason)
        # The detail is the reason's value and nothing else -- `Rejected` carries no free-form
        # text, so a 413 or 422 body cannot echo a byte of the payload back to the sender.
        raise HTTPException(exc.status, exc.reason.value) from exc

    row = one("""INSERT INTO product_events (user_email, event, props, event_id, source,
                                             source_ts, id_mismatch)
                 VALUES (%s,%s,%s,%s,'webhook',%s,%s)
                 ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING
                 RETURNING id""",
             (accepted.email, accepted.event, json.dumps(accepted.props), accepted.event_id,
              accepted.source_ts, accepted.id_mismatch))
    if row is None:
        accepted = replace(accepted, duplicate=True)

    # 202 for a name outside the vocabulary (R2.7): recorded, and the bridge is told the event was
    # parked rather than acted on. 200 for everything else, a duplicate included (R3.2).
    response.status_code = 200 if accepted.event in ingest.EVENT_NAMES else 202
    body = {"ok": True, "event_id": accepted.event_id, "duplicate": accepted.duplicate}

    handler = DISPATCH.get(accepted.event)
    if accepted.duplicate or handler is None:
        return body
    try:
        body.update(handler(accepted))
    except Exception as exc:  # noqa: BLE001 - every failure downstream of the commit lands here
        _record_dispatch_failure(accepted, exc)
        body["dispatch_failed"] = True
    return body


#: When a `last_active` row says the user was last active (R21.6), as a SQL expression over a
#: `product_events` row aliased `a`.
#:
#: `props.last_active_at` is **accepted and never validated**: R21.5 and R21.6 say Event_Ingest
#: shall accept those timestamps, and `ingest.REQUIRED_PROPS` deliberately does not list them, so
#: the column can hold any JSON string a bridge sent -- including `"yesterday"`. A bare
#: `(a.props->>'last_active_at')::timestamptz` would raise *invalid input syntax* on such a row,
#: and because `/activation/run` loops over every nudge in one request, one malformed value would
#: take down all four audiences rather than just this one. The regex guard is what keeps a bad
#: value a skipped row instead of a failed job; `CASE` is what keeps the cast from being evaluated
#: for a row the guard rejected.
#:
#: The fallbacks are ordered by how directly each knows the answer: the SaaS-supplied timestamp,
#: then `source_ts` -- the row-change time the digest is taken over, which for a `last_active`
#: row *is* when activity was observed -- and finally `occurred_at`, when Growth_OS recorded the
#: delivery. A `last_active` row always yields some time, so a guard failure costs precision and
#: never silently drops the user out of the audience.
LAST_ACTIVE_AT = """COALESCE(
        CASE WHEN a.props->>'last_active_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}'
             THEN (a.props->>'last_active_at')::timestamptz END,
        a.source_ts, a.occurred_at)"""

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
    # R21.6: churn is decided by the last-active timestamp, not by the absence of other events.
    # The old test -- "no event other than `subscribed` in ten days" -- called a paying, happy
    # user idle because nothing else happened to be recorded for them, and called a user active
    # because an unrelated event arrived. `last_active` now carries the fact directly, so the
    # query reads it and a user with no `last_active` row is **not** nudged: absent telemetry is
    # not evidence of churn, and the failure that matters here is mailing a healthy subscriber.
    "churn_risk": """SELECT DISTINCT s.user_email FROM product_events s WHERE s.event='subscribed'
        AND NOT EXISTS (SELECT 1 FROM product_events x WHERE x.user_email=s.user_email AND x.event='cancelled')
        AND EXISTS (SELECT 1 FROM product_events a WHERE a.user_email=s.user_email AND a.event='last_active')
        AND NOT EXISTS (SELECT 1 FROM product_events a WHERE a.user_email=s.user_email
                        AND a.event='last_active' AND """ + LAST_ACTIVE_AT + """ > now()-interval '10 days')""",
}


def nudge_audience(nudge: str, limit: int = 50) -> list[dict]:
    """Who one nudge is due for: the audience query, minus the suppressed and the already-sent.

    A named function rather than an expression inside the loop, so that a test can assert the
    audience a nudge actually selects. The composition is the part worth testing -- the `%s`
    placeholders, and the braces a quantifier in `LAST_ACTIVE_AT` puts inside an f-string -- and a
    test that rebuilt the query itself would assert its own copy rather than this one.
    """
    return q(f"""{NUDGE_SQL[nudge]} AND s.user_email NOT IN (SELECT email FROM suppression)
             AND NOT EXISTS (SELECT 1 FROM nudges_sent n
                             WHERE n.user_email=s.user_email AND n.nudge=%s)
             LIMIT %s""", (nudge, limit))


@app.post("/activation/run", dependencies=[Depends(require_key)])
def run_activation(max_per_nudge: int = 50):
    created = {}
    for nudge in NUDGE_SQL:
        users = nudge_audience(nudge, max_per_nudge)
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

