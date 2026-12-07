"""Content autopilot: scheduled AI generation that files reviewable posts, and optionally releases them.

THE PROBLEM THIS SOLVES.

Everything needed to *publish* existed -- providers, the approval gate, the scheduler, retries --
and everything needed to *draft* existed -- `llm.draft_content`, the studio. What did not exist was
anything that connected them on a clock: every post began with a human typing a topic into a form.
A "plan" here is that missing standing instruction: "draft something for these destinations about
this many times a week".

THE GATE IS NOT BYPASSED, AND THE ONE SWITCH THAT GOES FURTHER IS NARROW.

A firing generates text and calls `publishing.create_item`, the only writer of targets and the
approval trail. The result is an ordinary item awaiting review: compliance already ran, per-platform
limits already applied, the note says it is AI-generated and unedited. From there the existing rules
are untouched.

`auto_approve` is the single way a plan carries on to publication without a person clicking
approve, and it is deliberately hard to turn on:

  * it only takes effect for a plan created by the organisation **owner** (re-checked on every
    firing, so demoting that owner switches it off);
  * the approval goes through `publishing.approve` like anyone's, so a blocking compliance finding
    or an over-limit body still refuses it -- the item then simply waits for a human;
  * the approval row carries the plan's name, so the audit trail shows who pre-authorised it;
  * the destination gates (verified, confirmed, promotional clearance, frequency) still run at
    publish time inside each provider.

COST CONTROL. A tick fires at most `AUTOPILOT_MAX_PER_TICK` plans, and the whole feature is off
unless `AUTOPILOT_ENABLED=true`. Each firing is one model call per destination.

IDEMPOTENCY. The sweep enqueues with a key that includes the plan's run counter, and the handler
claims the firing with a guarded UPDATE, so two ticks, two workers or a retry cannot draft the same
slot twice.
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import auth, connectors, jobs, llm, media, notify, publishing, social
from .auth import ROLE_RANK, audit
from .common import require_admin, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["autopilot"])

#: Platforms that cannot be drafted from text alone, with the reason. A firing skips them by name
#: rather than filing an item the reviewer could never approve.
NEEDS_MEDIA = {"instagram": "Instagram has no text-only post", "youtube": "YouTube needs a video"}


def enabled() -> bool:
    return connectors._flag("AUTOPILOT_ENABLED", False)


def _max_per_tick() -> int:
    try:
        return max(1, int(connectors._env("AUTOPILOT_MAX_PER_TICK", "3")))
    except ValueError:
        return 3


def next_slot(hour_utc: int, now: datetime | None = None, *, lead_minutes: int = 10) -> datetime:
    """The next occurrence of `hour_utc`:00 that is at least `lead_minutes` away."""
    now = now or datetime.now(timezone.utc)
    slot = now.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
    while slot < now + timedelta(minutes=lead_minutes):
        slot += timedelta(days=1)
    return slot


# ---------------------------------------------------------------------------------------------
# topic choice
# ---------------------------------------------------------------------------------------------

def pick_angle(plan: dict, index: int) -> str:
    angles = [a for a in (plan.get("angles") or []) if a in llm.ANGLES] or ["educational"]
    return angles[index % len(angles)]


def pick_topic(plan: dict, index: int) -> str:
    """The next topic from the pool, or one the model proposes when the pool is empty.

    The model is told what was covered recently, because without that a daily plan converges on
    the same three subjects.
    """
    pool = [t.strip() for t in (plan.get("topics") or []) if t and t.strip()]
    if pool:
        return pool[index % len(pool)]
    recent = [r["topic"] for r in q(
        """SELECT topic FROM autopilot_runs WHERE plan_id = %s AND topic <> ''
            ORDER BY created_at DESC LIMIT 15""", (plan["id"],))]
    out = llm.complete_json(
        "Propose ONE specific, genuinely useful social post topic for VyomQuant, an algorithmic "
        "crypto trading platform (backtesting, paper trading, Signal Trace explanations, fees and "
        "slippage, Indian crypto tax mechanics, risk sizing). Avoid these recent topics: "
        f"{recent or 'none yet'}. JSON key: topic (one sentence, no hype, no return claims).",
        fast=True)
    topic = str(out.get("topic") or "").strip()
    if not topic:
        raise ValueError("The model returned no topic.")
    return topic[:300]


# ---------------------------------------------------------------------------------------------
# the sweep (producer) and the handler (worker)
# ---------------------------------------------------------------------------------------------

def sweep() -> int:
    """Queue a firing for every enabled plan that is due. Cheap, bounded, idempotent."""
    if not enabled():
        return 0
    due = q("""SELECT id, org_id, run_count FROM autopilot_plans
                WHERE enabled AND next_due_at <= now()
                ORDER BY next_due_at LIMIT %s""", (_max_per_tick(),))
    for plan in due:
        jobs.enqueue("autopilot_generate", {"plan_id": plan["id"]}, org_id=plan["org_id"],
                     idempotency_key=f"autopilot:{plan['id']}:{plan['run_count']}",
                     max_attempts=2)
    return len(due)


def _record(plan: dict, status: str, detail: str, *, topic: str = "", angle: str = "",
            item_id: int | None = None) -> None:
    q("""INSERT INTO autopilot_runs (org_id, plan_id, item_id, topic, angle, status, detail)
         VALUES (%s,%s,%s,%s,%s,%s,%s)""",
      (plan["org_id"], plan["id"], item_id, topic[:300], angle, status, detail[:1000]))


def _owner_of(plan: dict) -> dict | None:
    """The user a firing acts as: the plan's creator, if they still exist in this organisation."""
    return one("""SELECT id, email, name, role, org_id FROM users
                   WHERE id = %s AND org_id = %s""", (plan.get("created_by"), plan["org_id"]))


def _generate(topic: str, angle: str, platform: str) -> tuple[str, dict | None, str]:
    try:
        d = llm.draft_content(topic, platform, angle)
        if not d or not (d.get("body") or "").strip():
            return platform, None, "the model returned an empty draft"
        return platform, d, ""
    except Exception as exc:  # noqa: BLE001 -- one platform failing must not lose the others
        return platform, None, str(exc)[:200]


def _destination_options(platform: str) -> dict:
    if platform == "devto":
        tags = connectors._env("AUTOPILOT_DEVTO_TAGS", "algotrading,crypto,trading,python")
        return {"tags": [t.strip() for t in tags.split(",") if t.strip()]}
    return {}


def run_plan(plan_id: int) -> dict:
    """One firing. Returns a summary dict; never raises for an expected refusal."""
    if not enabled():
        return {"skipped": "AUTOPILOT_ENABLED is false"}
    social.register()
    # The claim. Guarded by `next_due_at <= now()` so two workers, two ticks or a retry cannot
    # fire the same slot twice: only one UPDATE changes the row. The next slot is computed in SQL
    # from the plan's own cadence in the same statement.
    plan = one("""UPDATE autopilot_plans
                     SET last_run_at = now(), run_count = run_count + 1,
                         next_due_at = now() + (168.0 / posts_per_week) * interval '1 hour',
                         updated_at = now()
                   WHERE id = %s AND enabled AND next_due_at <= now() RETURNING *""",
               (plan_id,))
    if plan is None:
        return {"skipped": "plan is disabled, gone, or already fired for this slot"}
    index = plan["run_count"] - 1

    user = _owner_of(plan)
    if user is None:
        _record(plan, "failed", "The plan's creator no longer exists, so there is nobody to file "
                                "the item as. Re-create the plan.")
        return {"failed": "no creator"}

    angle = pick_angle(plan, index)
    try:
        topic = pick_topic(plan, index)
    except Exception as exc:  # noqa: BLE001
        _retry_soon(plan_id)
        _record(plan, "failed", f"Could not choose a topic: {exc}", angle=angle)
        return {"failed": "topic"}

    chosen, skipped = [], []
    for dest_id in plan["destination_ids"] or []:
        dest = social.destination(int(dest_id), plan["org_id"])
        if dest is None:
            skipped.append(f"destination #{dest_id} no longer exists")
        elif dest["platform"] in NEEDS_MEDIA:
            skipped.append(f"{dest['destination_name']}: {NEEDS_MEDIA[dest['platform']]}")
        elif dest["platform"] not in media.PLATFORM_SPECS:
            skipped.append(f"{dest['destination_name']}: no limits recorded for "
                           f"{dest['platform']}")
        elif dest["status"] not in social.PUBLISHABLE_STATUS:
            skipped.append(f"{dest['destination_name']} is {dest['status']}, not active")
        else:
            chosen.append(dest)
    if not chosen:
        _record(plan, "skipped", "No usable destination. " + "; ".join(skipped), topic=topic,
                angle=angle)
        return {"skipped": "no usable destination", "reasons": skipped}

    platforms = list(dict.fromkeys(d["platform"] for d in chosen))
    with ThreadPoolExecutor(max_workers=min(6, len(platforms))) as pool:
        drafts = {p: (d, err) for p, d, err in
                  pool.map(lambda p: _generate(topic, angle, p), platforms)}

    entries, failed = [], []
    for dest in chosen:
        d, err = drafts[dest["platform"]]
        if d is None:
            failed.append(f"{dest['destination_name']}: {err}")
            continue
        entries.append({"destination_id": dest["id"], "platform": dest["platform"],
                        "title": (d.get("title") or topic)[:300], "body": d["body"].strip(),
                        "options": _destination_options(dest["platform"])})
    if not entries:
        _retry_soon(plan_id)
        _record(plan, "failed", "No draft could be generated. " + "; ".join(failed),
                topic=topic, angle=angle)
        return {"failed": "no drafts", "reasons": failed}

    note = (f"Autopilot plan #{plan['id']} '{plan['name']}', angle '{angle}'. AI-generated and "
            f"unedited -- read it before approving."
            + (f" Not drafted: {'; '.join(skipped + failed)}." if skipped or failed else ""))
    prior = auth.CURRENT_USER.get()
    auth.CURRENT_USER.set(user)
    try:
        item = publishing.create_item(org_id=plan["org_id"], creator=user,
                                      title=f"[Autopilot] {topic}"[:300],
                                      body=entries[0]["body"], platforms=[],
                                      destinations=entries, note=note)
        status, detail = "drafted", f"{len(entries)} destination(s) filed for review."
        if plan["auto_approve"]:
            status, detail = _auto_release(plan, user, item, detail)
        _record(plan, status, detail, topic=topic, angle=angle, item_id=item["id"])
        if status == "drafted":
            _tell_reviewers(plan, item, topic)
    finally:
        auth.CURRENT_USER.set(prior)
    audit("autopilot_fired", f"plan #{plan['id']}", f"item #{item['id']}: {topic[:100]}",
          user=user)
    return {"item_id": item["id"], "status": status, "destinations": len(entries),
            "not_drafted": skipped + failed}


def _retry_soon(plan_id: int) -> None:
    """After a total failure, try again in an hour rather than waiting a full interval."""
    q("""UPDATE autopilot_plans SET next_due_at = now() + interval '1 hour',
                                  run_count = GREATEST(run_count - 1, 0)
          WHERE id = %s""", (plan_id,))


def _auto_release(plan: dict, user: dict, item: dict, detail: str) -> tuple[str, str]:
    """Approve and schedule, if the plan is allowed to and the gate agrees.

    Anything short of a clean approval leaves the item awaiting a human, with the reason in the
    run's detail -- an auto-approval that fails is a normal outcome, not an error.
    """
    if user["role"] != "owner":
        return "drafted", (detail + " Auto-approve is set but the plan's creator is no longer "
                                    "the organisation owner, so it was not applied.")
    result = publishing.approve(
        item["id"], user, mode="bulk",
        note=f"Pre-authorised by owner through autopilot plan #{plan['id']} '{plan['name']}'.")
    if not result["approved"]:
        why = "; ".join(f"{r['platform']}: {r['reason']}" for r in result["refused"])
        return "drafted", f"{detail} Not auto-approved: {why or 'no destination was approvable'}"
    if result["auto_published"]:
        return "approved", (f"{detail} Approved; organisation auto-publish queued "
                            f"{len(result['auto_published'])} destination(s).")
    when = next_slot(plan["post_hour_utc"])
    scheduled = publishing.schedule(item["id"], user, when=when)
    return "scheduled", (f"{detail} Approved and scheduled for {when:%Y-%m-%d %H:%M} UTC on "
                         f"{', '.join(scheduled['scheduled'])}.")


def _tell_reviewers(plan: dict, item: dict, topic: str) -> None:
    try:
        audience = publishing._reviewer_ids(plan["org_id"])
        notify.notify(sorted(audience), category="content", kind="autopilot_draft",
                      title=f"Autopilot drafted: {topic[:70]}",
                      body=f"Plan '{plan['name']}' filed an item for review.",
                      link=f"/admin/publishing/{item['id']}", entity_type="social_content_item",
                      entity_id=item["id"], org_id=plan["org_id"])
    except Exception:  # noqa: BLE001 -- a missed notification must not undo a filed draft
        log.exception("autopilot notification failed for plan %s", plan["id"])


@jobs.handler("autopilot_generate")
def autopilot_generate_job(job: dict) -> dict:
    plan_id = int((job.get("payload") or {}).get("plan_id") or 0)
    if not plan_id:
        return {"skipped": "no plan_id in the payload"}
    return run_plan(plan_id)


# ---------------------------------------------------------------------------------------------
# operator surface
# ---------------------------------------------------------------------------------------------

def _plans(org_id: int) -> list[dict]:
    return q("""SELECT p.*, (SELECT count(*) FROM autopilot_runs r WHERE r.plan_id = p.id
                              AND r.status = 'failed') AS failures
                  FROM autopilot_plans p WHERE p.org_id = %s ORDER BY p.id DESC""", (org_id,))


def _runs(org_id: int, limit: int = 25) -> list[dict]:
    return q("""SELECT r.*, p.name AS plan_name FROM autopilot_runs r
                  JOIN autopilot_plans p ON p.id = r.plan_id
                 WHERE r.org_id = %s ORDER BY r.created_at DESC LIMIT %s""", (org_id, limit))


@router.get("/admin/autopilot", response_class=HTMLResponse)
def autopilot_page(user=Depends(require_viewer), msg: str = "", error: str = ""):
    org_id = require_org()
    is_admin = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["admin"]
    is_owner = user["role"] == "owner"
    dests = social.list_destinations(org_id)
    usable = [d for d in dests if d["status"] in social.PUBLISHABLE_STATUS]
    state = ("<span class='pill ok'>ON</span>" if enabled() else
             "<span class='pill bad'>OFF</span> Set <code>AUTOPILOT_ENABLED=true</code> to let "
             "plans fire; until then they are stored and do nothing.")
    flash = (f'<div class=warnbox><b>{esc(error)}</b></div>' if error else "") + \
            (f'<div class=card style="padding:8px 12px">{esc(msg)}</div>' if msg else "")

    cards = []
    for p in _plans(org_id):
        names = {d["id"]: f"{d['platform']} · {d['destination_name']}" for d in dests}
        targets = ", ".join(esc(names.get(i, f"#{i} (gone)")) for i in p["destination_ids"]) \
            or "<i>none</i>"
        controls = ""
        if is_admin:
            controls = (
                f'<form method=post action="/admin/autopilot/{p["id"]}/toggle" style="display:inline">'
                f'<button class=btn>{"Pause" if p["enabled"] else "Enable"}</button></form> '
                f'<form method=post action="/admin/autopilot/{p["id"]}/run" style="display:inline">'
                f'<button class="btn ghost">Run now</button></form> '
                f'<form method=post action="/admin/autopilot/{p["id"]}/delete" style="display:inline" '
                f'onsubmit="return confirm(\'Delete this plan?\')"><button class="btn ghost">'
                f'Delete</button></form>')
        cards.append(f"""<div class=card><b>{esc(p['name'])}</b>
  {"<span class='pill ok'>enabled</span>" if p['enabled'] else "<span class=pill>paused</span>"}
  {"<span class='pill warn'>auto-approve</span>" if p['auto_approve'] else ""}
  <div class=muted>{p['posts_per_week']}/week · next {p['next_due_at']:%Y-%m-%d %H:%M} UTC ·
  {p['run_count']} run(s) · {p['failures']} failure(s)</div>
  <div class=muted>Destinations: {targets}</div>
  <div class=muted>Angles: {esc(', '.join(p['angles']))} ·
  Topics: {esc('; '.join(p['topics'])) or 'model proposes'}</div>
  <div style="margin-top:6px">{controls}</div></div>""")

    run_rows = "".join(
        f"<tr><td>{r['created_at']:%m-%d %H:%M}</td><td>{esc(r['plan_name'])}</td>"
        f"<td><span class=pill>{esc(r['status'])}</span></td><td>{esc(r['topic'][:80])}</td>"
        f"<td>{esc(r['detail'][:160])}</td><td>"
        + (f'<a href="/admin/publishing/{r["item_id"]}">item #{r["item_id"]}</a>'
           if r["item_id"] else "") + "</td></tr>" for r in _runs(org_id))

    dest_opts = "".join(
        f'<label class=chk><input type=checkbox name=destination_ids value="{d["id"]}"> '
        f'{esc(d["platform"])} · {esc(d["destination_name"])}</label><br>' for d in usable) \
        or "<i>No active destinations yet. Connect and verify one on /admin/social.</i>"
    angle_opts = "".join(
        f'<label class=chk><input type=checkbox name=angles value="{a}" checked> {a}</label> '
        for a in llm.ANGLES)
    approve_box = (
        '<label class=chk><input type=checkbox name=auto_approve value=1> Auto-approve and '
        'schedule (owner only: the item is still checked by the compliance gate)</label>'
        if is_owner else
        '<span class=muted>Auto-approve is available to the organisation owner only. Plans you '
        'create file drafts for review.</span>')
    form = f"""<form method=post action="/admin/autopilot/create" class=card>
  <div class=row style="align-items:flex-end">
    <div style="flex:1;min-width:200px"><label>Plan name</label>
      <input name=name required placeholder="Weekly education"></div>
    <div><label>Posts per week</label>
      <input name=posts_per_week type=number min=1 max=21 value=3 style="width:90px"></div>
    <div><label>Post hour (UTC)</label>
      <input name=post_hour_utc type=number min=0 max=23 value=4 style="width:90px"></div>
  </div>
  <div style="margin-top:8px"><label>Destinations</label><br>{dest_opts}</div>
  <div style="margin-top:8px"><label>Angles</label><br>{angle_opts}</div>
  <div style="margin-top:8px"><label>Topic pool (one per line; empty lets the model propose)</label>
    <textarea name=topics rows=4 style="width:100%"></textarea></div>
  <div style="margin:8px 0">{approve_box}</div>
  <button {"" if is_admin else "disabled"}>Create plan</button>
  {"" if is_admin else "<span class=muted>An administrator creates plans.</span>"}
</form>"""

    body = f"""<h1>Content autopilot</h1>
{flash}
<p class=muted>Plans draft AI content for your destinations on a cadence and file it for review.
Nothing publishes without approval unless the organisation owner sets a plan to auto-approve —
and even then the compliance gate and each destination's rules still apply. Autopilot is {state}</p>
{"".join(cards) or "<p class=muted>No plans yet.</p>"}
<h2>New plan</h2>
{form}
<h2>Recent runs</h2>
<table><tr><th>When</th><th>Plan</th><th>Result</th><th>Topic</th><th>Detail</th><th></th></tr>
{run_rows or "<tr><td colspan=6 class=muted>Nothing has fired yet.</td></tr>"}</table>
<p><a href="/admin/social">&larr; Social publishing</a></p>"""
    return admin_page("Content autopilot", body, "autopilot", notify.unread_count(user["id"]))


def _redirect(msg: str = "", error: str = "") -> RedirectResponse:
    from urllib.parse import quote_plus
    return RedirectResponse(
        "/admin/autopilot?" + (f"error={quote_plus(error)}" if error else f"msg={quote_plus(msg)}"),
        303)


@router.post("/admin/autopilot/create")
async def autopilot_create(request: Request, user=Depends(require_admin)):
    org_id = require_org()
    form = await request.form()
    name = (form.get("name") or "").strip()[:120]
    if not name:
        return _redirect(error="Give the plan a name.")
    wanted = [int(v) for v in form.getlist("destination_ids") if str(v).isdigit()]
    valid = [d["id"] for d in social.list_destinations(org_id) if d["id"] in wanted]
    if not valid:
        return _redirect(error="Choose at least one destination of this organisation.")
    angles = [a for a in form.getlist("angles") if a in llm.ANGLES] or ["educational"]
    topics = [t.strip()[:300] for t in (form.get("topics") or "").splitlines() if t.strip()][:60]
    try:
        per_week = max(1, min(21, int(form.get("posts_per_week") or 3)))
        hour = max(0, min(23, int(form.get("post_hour_utc") or 4)))
    except ValueError:
        return _redirect(error="Posts per week and the hour must be numbers.")
    auto = bool(form.get("auto_approve")) and user["role"] == "owner"
    row = one("""INSERT INTO autopilot_plans
                   (org_id, name, enabled, destination_ids, topics, angles, posts_per_week,
                    post_hour_utc, auto_approve, created_by)
                 VALUES (%s,%s,false,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
              (org_id, name, valid, topics, angles, per_week, hour, auto, user["id"]))
    audit("autopilot_plan_created", f"plan #{row['id']}",
          f"{name}; {per_week}/week; {len(valid)} destination(s); auto_approve={auto}")
    return _redirect(msg="Plan created paused. Enable it when you are ready.")


def _own_plan(plan_id: int, org_id: int) -> dict | None:
    return one("SELECT * FROM autopilot_plans WHERE id = %s AND org_id = %s", (plan_id, org_id))


@router.post("/admin/autopilot/{plan_id}/toggle")
def autopilot_toggle(plan_id: int, user=Depends(require_admin)):
    org_id = require_org()
    plan = _own_plan(plan_id, org_id)
    if plan is None:
        return _redirect(error="No such plan.")
    q("""UPDATE autopilot_plans SET enabled = NOT enabled,
                                    next_due_at = CASE WHEN enabled THEN next_due_at ELSE now() END,
                                    updated_at = now() WHERE id = %s""", (plan_id,))
    audit("autopilot_plan_toggled", f"plan #{plan_id}", f"enabled={not plan['enabled']}")
    return _redirect(msg=f"Plan {'paused' if plan['enabled'] else 'enabled'}.")


@router.post("/admin/autopilot/{plan_id}/run")
def autopilot_run_now(plan_id: int, user=Depends(require_admin)):
    org_id = require_org()
    plan = _own_plan(plan_id, org_id)
    if plan is None:
        return _redirect(error="No such plan.")
    if not enabled():
        return _redirect(error="AUTOPILOT_ENABLED is false, so nothing will run. Set it and "
                               "redeploy.")
    if not plan["enabled"]:
        return _redirect(error="Enable the plan first.")
    q("UPDATE autopilot_plans SET next_due_at = now() WHERE id = %s", (plan_id,))
    jobs.enqueue("autopilot_generate", {"plan_id": plan_id}, org_id=org_id, max_attempts=2,
                 idempotency_key=f"autopilot:{plan_id}:{plan['run_count']}")
    return _redirect(msg="Queued. The draft appears in the approval queue within a minute or two.")


@router.post("/admin/autopilot/{plan_id}/delete")
def autopilot_delete(plan_id: int, user=Depends(require_admin)):
    org_id = require_org()
    if _own_plan(plan_id, org_id) is None:
        return _redirect(error="No such plan.")
    q("DELETE FROM autopilot_plans WHERE id = %s AND org_id = %s", (plan_id, org_id))
    audit("autopilot_plan_deleted", f"plan #{plan_id}", "")
    return _redirect(msg="Plan deleted. Items it already filed are untouched.")
